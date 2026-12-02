"""Transmission map, find-sides, and degree jog.

The window opens empty. A map scan fills it. Scan positions come from the
T% circle inside the aperture, not from shapes drawn on a photo.
"""

import logging
import queue
import threading
import time
from pathlib import Path

import numpy as np
from difra.gui.qt_compat import Qt, QTimer
from difra.gui.qt_compat import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QInputDialog,
    QLineEdit,
    QDoubleSpinBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)
import matplotlib
from matplotlib import cm
from matplotlib.backends.backend_qt5agg import FigureCanvasQTAgg
from matplotlib.figure import Figure
from matplotlib.patches import Circle, Rectangle

from difra.gui.main_window_ext.technical.degree_motor import (
    MOTOR_ACCEL,
    MOTOR_AXIS,
    MOTOR_BAUD,
    MOTOR_CURRENT,
    MOTOR_DEG,
    MOTOR_MICROSTEPS,
    MOTOR_STEPS_PER_MM,
    DegreeMotor,
)
from difra.gui.main_window_ext.technical.scan_config import (
    point_edge_margin_px,
    point_min_distance_px,
    point_target_tolerance,
    point_targets,
    save_point_settings,
    sides_exposure_s,
    sides_use_sweep,
    sides_sweep_mm,
    sides_sweep_speed_fraction,
)
from difra.gui.main_window_ext.technical.sides_progress import SidesProgressDialog
from difra.gui.main_window_ext.technical.operator_mode import operator_mode
from difra.gui.main_window_ext.technical.sample_disk import (
    EMPTY_INDEX,
    SAMPLE_COUNT,
    SAMPLE_STEP_DEG,
    SampleDiskWidget,
    empty_angle_deg,
    sample_name,
)
from difra.gui.main_window_ext.technical.map_stage import (
    BEAMSTOP_OUT_DEG,
    STAGE_MAX_MM,
    STAGE_MIN_MM,
    BeamstopNotConfirmed,
    beamstop_move,
    _combine_chips,
    frame_sums,
    grab_chips,
    grab_primary,
    enable_axis,
    home_axis,
    move_xy,
    read_xy,
    stop_stage,
    sweep_to,
    verify_beamstop,
)

logger = logging.getLogger(__name__)

MAP_AUTO_CONTINUES = 8
SAMPLE_WAIT_S = 2.5
DETECTOR_OFFSET_DEG = 62.6# home -> detector; setup degree_motor.detector_offset_deg overrides


MAP_STEPS_ACROSS = 20
MAP_INNER_MARGIN_MM = 0.1   # fallback when the map step is not known yet
HOME_LOST_TRIES = 3
HOME_SWEEP_DEG = 360.0      # one continuous turn while watching the camera
HOME_SWEEP_CHECK_S = 0.1    # camera check interval during the sweep
HOME_RED_FRACTION = 0.01    # red share of the image that counts as found
HOME_JUMP_MAX_DEG = 45.0    # largest single homing move
# Direction of the homing search sweep (other moves take the shortest way round).
ROTATION_DIRECTION = +1
# Map figure layout (figure fractions: left, bottom, width, height), fixed so it never moves.
MAP_AXES_RECT = [0.10, 0.08, 0.72, 0.86]
MAP_CBAR_RECT = [0.86, 0.08, 0.03, 0.86]
HOME_LOST_BACK_DEG = 5.0
HOME_MAX_MOVES = 30         # moves by the measured angle before giving up
HOME_MAX_WORSE = 4          # moves in a row that did not get closer before giving up
HOME_NOISE_DEG = 0.1        # angle readings closer than this count as no change
HOME_THRESHOLD_DEG = 1.0   # homed when the red line is level within ± this (setup degree_motor.home_threshold_deg)
MAP_CMAPS = ("hot", "turbo", "plasma", "viridis", "inferno", "magma", "RdBu_r", "coolwarm")


def _lookup_cmap(name):
    registry = getattr(matplotlib, "colormaps", None)
    if registry is not None:
        return registry[name]
    return cm.get_cmap(name)


def available_map_cmaps():
    """The stage GUI's map colormaps that this matplotlib has, hot first."""
    names = []
    for name in MAP_CMAPS:
        try:
            _lookup_cmap(name)
            names.append(name)
        except Exception:
            pass
    return names or ["hot"]


def map_cmap(name):
    try:
        cmap = _lookup_cmap(name or "hot")
    except Exception:
        cmap = _lookup_cmap("hot")
    return cmap.copy() if hasattr(cmap, "copy") else cmap
SIDES_COARSE_MM = 1.0
SIDES_RESOLUTION_MM = 0.2
SIDES_ROUND_MM = 0.1
NICE_STEPS = (1.0, 2.0, 2.5, 4.0, 5.0)


def _typed_number(text):
    try:
        return float(str(text).strip())
    except (TypeError, ValueError):
        return None


class MapRange:
    """Min / Max boxes for a map's colour range, in the map's own units (T % is 0-100,
    ROI is counts). Blank = auto (the data's lowest / highest value). Each map kind
    (T %, ROI) keeps its own numbers."""

    def __init__(self, layout, on_change, kind):
        self.low = QLineEdit()
        self.high = QLineEdit()
        self.captions = []
        for label, box, which in (("Min", self.low, "lowest"), ("Max", self.high, "highest")):
            box.setPlaceholderText("auto")
            box.setFixedWidth(64)
            box.setToolTip(
                "Colour scale %s value, in the map's own units (T: 0-100; ROI: counts). "
                "Blank = auto, the map's %s value." % (label.lower(), which)
            )
            box.editingFinished.connect(on_change)
            caption = QLabel(label)
            self.captions.append(caption)
            layout.addWidget(caption)
            layout.addWidget(box)
        self._kind = kind
        self._saved = {}

    def switch(self, kind):
        """The shown map changed (T % <-> ROI): keep each one's typed numbers."""
        if kind == self._kind:
            return
        self._saved[self._kind] = (self.low.text(), self.high.text())
        self._kind = kind
        low, high = self._saved.get(kind, ("", ""))
        self.low.setText(low)
        self.high.setText(high)

    def limits(self, data):
        finite = np.asarray(data, dtype=float)
        finite = finite[np.isfinite(finite)]
        lo = float(finite.min()) if finite.size else 0.0
        hi = float(finite.max()) if finite.size else 1.0
        typed_lo = _typed_number(self.low.text())
        typed_hi = _typed_number(self.high.text())
        if typed_lo is not None:
            lo = typed_lo
        if typed_hi is not None:
            hi = typed_hi
        if hi <= lo:
            hi = lo + (abs(lo) * 1e-3 or 1.0)
        return lo, hi


def nice_step(raw):
    """Round down to 0.1, 0.2, 0.25, 0.4, 0.5, 1, 2, 2.5, 4, 5... (x10 per decade)."""
    if not np.isfinite(raw) or raw <= 0:
        return None
    decade = 10.0 ** np.floor(np.log10(raw) + 1e-9)
    for nice in reversed(NICE_STEPS):
        value = nice * decade
        if value <= raw * (1.0 + 1e-9):
            return float(round(value, 6))
    return float(round(decade, 6))


def short_message(text, limit=220):
    """One readable line: the 'details' of a gRPC error instead of its whole dump, no newlines."""
    import re

    text = str(text)
    match = re.search(r'details\s*=\s*"([^"]*)"', text)
    if match:
        head = text.split("<", 1)[0].strip()
        text = ("%s %s" % (head, match.group(1))).strip()
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def local_variance(tmap, with_count=False):
    """T variance over each cell's 3x3 neighbourhood (finite cells only; NaN if < 5).

    with_count=True also returns how many of the 9 kernel cells are on the map.
    """
    tmap = np.asarray(tmap, dtype=float)
    rows, cols = tmap.shape
    padded = np.pad(tmap, 1, mode="constant", constant_values=np.nan)
    stack = np.stack([padded[dr:dr + rows, dc:dc + cols] for dr in range(3) for dc in range(3)])
    count = np.sum(np.isfinite(stack), axis=0)
    import warnings

    with warnings.catch_warnings(), np.errstate(all="ignore"):
        warnings.simplefilter("ignore", RuntimeWarning)  # all-NaN neighbourhoods outside the map
        var = np.nanvar(stack, axis=0)
    var[(count < 5) | ~np.isfinite(tmap)] = np.nan
    return (var, count) if with_count else var


def choose_points(xs, ys, tmap, circle, step, targets, tolerance, margin_px, min_distance_px=1.0):
    """One cell per target T %, each used once, inside the circle less margin_px steps.

    Points stay at least min_distance_px map pixels apart (centre to centre).
    Each cell is judged on its 3x3 kernel: score = |T - target| + std of T in the
    kernel (both in %), lowest wins, so a point is both close to the target and
    in an even area. Cells with a full kernel (all 9 on the map) are preferred.
    Candidates are cells within `tolerance` % of the target; if there are none,
    the cell with the closest T is used.
    """
    xs = np.asarray(xs, dtype=float)
    ys = np.asarray(ys, dtype=float)
    tmap = np.asarray(tmap, dtype=float)
    cx, cy, radius = circle
    xx, yy = np.meshgrid(xs, ys)
    limit = float(radius) - float(margin_px) * float(step)
    inside = np.isfinite(tmap) & (np.hypot(xx - cx, yy - cy) <= limit + 1e-9)
    var, count = local_variance(tmap, with_count=True)
    std = np.sqrt(var)
    free = [(int(r), int(c)) for r, c in zip(*np.where(inside))]
    apart = max(float(min_distance_px), 0.0) * float(step)

    def too_close(cell):
        if apart <= 0:
            return False
        x = float(xs[cell[1]])
        y = float(ys[cell[0]])
        return any((x - p["x"]) ** 2 + (y - p["y"]) ** 2 < apart * apart - 1e-12 for p in points)

    def score(cell, target):
        return abs(float(tmap[cell]) - target) + float(std[cell])

    points = []
    for target in targets:
        if not free:
            break
        eligible = [cell for cell in free if not too_close(cell)]
        if not eligible:
            break
        near = [cell for cell in eligible if abs(float(tmap[cell]) - target) <= tolerance and np.isfinite(std[cell])]
        full = [cell for cell in near if count[cell] == 9]
        if full or near:
            cell = min(full or near, key=lambda c: (score(c, target), abs(float(tmap[c]) - target)))
            how = "closest + even (3x3)" if full else "closest + even (partial 3x3)"
        else:
            cell = min(eligible, key=lambda c: abs(float(tmap[c]) - target))
            how = "closest T (none within tolerance)"
        free.remove(cell)
        row, col = cell
        points.append({
            "x": float(xs[col]),
            "y": float(ys[row]),
            "t": float(tmap[row, col]),
            "target": float(target),
            "var": float(var[cell]) if np.isfinite(var[cell]) else None,
            "std": float(std[cell]) if np.isfinite(std[cell]) else None,
            "score": score(cell, target) if np.isfinite(std[cell]) else None,
            "how": how,
        })
    return points


def read_saved_map(session_path):
    """The transmission map stored in a sample's session container, or None.

    Returns {"xs", "ys", "roi", "attrs"}; read only.
    """
    import h5py

    with h5py.File(str(session_path), "r") as handle:
        ana = handle.get("entry/analytical_measurements")
        if ana is None:
            return None
        for key in sorted(ana.keys()):
            group = ana[key]
            kind = group.attrs.get("analysis_type", "")
            if isinstance(kind, bytes):
                kind = kind.decode("utf-8", "replace")
            if str(kind) != "transmission_map" or "transmission_map" not in group:
                continue
            tmap = group["transmission_map"]
            attrs = {}
            for name in tmap.attrs:
                value = tmap.attrs[name]
                attrs[name] = value.decode("utf-8", "replace") if isinstance(value, bytes) else value
            return {
                "xs": np.asarray(tmap["x_mm"][()], dtype=float),
                "ys": np.asarray(tmap["y_mm"][()], dtype=float),
                "roi": np.asarray(tmap["roi_sum"][()], dtype=float),
                "attrs": attrs,
            }
    return None


class TransmissionMapWindow(QWidget):
    def __init__(self, owner):
        super().__init__(owner)
        self.owner = owner

        self.scan_xs = None
        self.scan_ys = None
        self.roi = None
        self.outside = None
        self.transmission = None
        self.i0 = None
        self.i0_manual = False
        self.bg_iy = None
        self.bg_ix = None
        self.map_seconds = None
        self.map_kind = "roi"
        self.map_mode = "transmission"  # or "scattering"
        self.map_save_path = None  # HDF5 chosen in the Start map save dialog
        self.iq_primary = None
        self.iq_secondary = None
        self.q_primary = None
        self.q_secondary = None
        self.scattering_distance_cm = None
        self.scattering_window = None
        self._scattering_dirty = False
        self._exposure_before_scattering = None
        self.sides = None
        self.scan_points = []
        self.map_label = None       # sample name when a saved map is shown for investigation
        self.disk_index_file = None  # last Scan Disk (or Disk Viewer pick): disk clicks load its maps
        # Beamstop-in I0 rates (ROI counts/s) of BACKGROUND / EMPTY / AGBH from Scan Disk.
        # Sample transmission is this map's own I0, not those rates.
        self.technical_i0 = {}
        self._abort = False
        self._busy = False
        settings = self._motor_settings()
        self._home_speed = settings.pop("home_speed_deg_s")
        self.motor = DegreeMotor(**settings)
        # He tube on same COM12 board (see he_tube_stage); ready after home X then Y.
        self._he_tube_ready = False
        self._he_tube_pos = {"X": None, "Y": None}

        root = QVBoxLayout(self)
        root.setContentsMargins(4, 2, 4, 2)
        root.setSpacing(2)

        # Always-visible state badges: rotation homed, I0 collected.
        badges = QHBoxLayout()
        badges.setSpacing(6)
        self.homed_badge = QLabel()
        self.i0_badge = QLabel()
        self.bg_badge = QLabel()
        for badge in (self.homed_badge, self.i0_badge, self.bg_badge):
            # Preferred + an explicit minimum: a longer badge text never widens the panel.
            badge.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
            badge.setMinimumWidth(190)
            badges.addWidget(badge)
        badges.addStretch(1)
        root.addLayout(badges)
        self._badge_state = None

        controls = QHBoxLayout()
        controls.setSpacing(4)
        self.x0 = self._spin(controls, "X0", -2.0)
        self.x1 = self._spin(controls, "X1", 2.0)
        self.y0 = self._spin(controls, "Y0", -2.0)
        self.y1 = self._spin(controls, "Y1", 2.0)
        self.step = self._spin(controls, "Step", 0.5, step=0.1, decimals=3)
        from difra.gui.main_window_ext.technical.distance_settings import map_exposure_s

        # Starts at map_exposure_s from the setup; Scan Disk always uses the setup value.
        self.exposure = self._spin(
            controls, "s", map_exposure_s(getattr(owner, "config", None)), step=0.01, decimals=3
        )
        self.exposure.setToolTip("Exposure per map pixel (s). Starts at map_exposure_s in the setup config.")
        self._mode_caption = QLabel("Mode")
        controls.addWidget(self._mode_caption)
        self.mode_transmission = QPushButton("Transmission")
        self.mode_scattering = QPushButton("Scattering")
        self._map_mode_group = QButtonGroup(self)
        self._map_mode_group.setExclusive(True)
        for button, kind, tip in (
            (self.mode_transmission, "transmission",
             "Usual map: beamstop in, ROI / T % per cell"),
            (self.mode_scattering, "scattering",
             "Beamstop out, 1 s PRIMARY+SECONDARY per cell; live I(q) cubes you can scroll by q"),
        ):
            button.setCheckable(True)
            button.setToolTip(tip)
            self._map_mode_group.addButton(button)
            button.clicked.connect(lambda _c=False, name=kind: self._set_map_mode(name))
            controls.addWidget(button)
        self.mode_transmission.setChecked(True)
        self.start_btn = QPushButton("Start map")
        self.stop_btn = QPushButton("Stop")
        self.start_btn.clicked.connect(self.start_map)
        self.stop_btn.clicked.connect(self.stop_work)
        self.sides_btn = QPushButton("Find sides")
        self.sides_btn.clicked.connect(self.start_find_sides)
        self.open_scattering_btn = QPushButton("Open scattering map")
        self.open_scattering_btn.setToolTip("Open the live scattering map viewer (PRIMARY/SECONDARY I(q) cubes)")
        self.open_scattering_btn.clicked.connect(self.open_scattering_viewer)
        self.save_tmap_btn = QPushButton("Save T% map")
        self.save_tmap_btn.setToolTip(
            "Write the current transmission %% map into the open sample session "
            "(same store Scan Disk uses). Needs an open session and a finished/partial map."
        )
        self.save_tmap_btn.clicked.connect(self.save_transmission_map)
        controls.addWidget(self.start_btn)
        controls.addWidget(self.stop_btn)
        controls.addWidget(self.sides_btn)
        controls.addWidget(self.open_scattering_btn)
        controls.addWidget(self.save_tmap_btn)
        self.map_range = MapRange(controls, self.redraw, self.map_kind)
        self.map_cmap = QComboBox()
        self.map_cmap.addItems(available_map_cmaps())
        self.map_cmap.setToolTip("Map colormap")
        self.map_cmap.currentTextChanged.connect(lambda _name: self.redraw())
        controls.addWidget(self.map_cmap)
        controls.addStretch(1)
        root.addLayout(controls)

        show = QHBoxLayout()
        show.setSpacing(4)
        self._show_caption = QLabel("Show")
        show.addWidget(self._show_caption)
        self.show_roi = QPushButton("ROI")
        self.show_t = QPushButton("T %")
        self._show_group = QButtonGroup(self)
        self._show_group.setExclusive(True)
        for button, kind in (
            (self.show_roi, "roi"),
            (self.show_t, "trans"),
        ):
            button.setCheckable(True)
            self._show_group.addButton(button)
            button.clicked.connect(lambda _checked=False, name=kind: self._set_map_kind(name))
            show.addWidget(button)
        self.show_roi.setChecked(True)
        self.detector_btn = QPushButton("Detector")
        self.detector_btn.clicked.connect(self.open_detector)
        self.scan_points_btn = QPushButton("Find Scan Points")
        self.circle_btn = self.scan_points_btn  # older name
        self.scan_points_btn.clicked.connect(self.find_scan_points)
        self.points_btn = QPushButton("Points…")
        self.points_btn.setToolTip("Point protocol: target T % per point, tolerance and edge margin")
        self.points_btn.clicked.connect(self.edit_point_protocol)
        self.scan_disk_btn = QPushButton("Scan Disk")
        self.scan_disk_btn.setToolTip(
            "Technical container from the disk (Dark, Background, Empty, AgBh, PONI), "
            "then Find sides, map and point measurements for each chosen sample."
        )
        self.scan_disk_btn.clicked.connect(self.start_scan_disk)
        self._scan_disk = None
        self._scan_disk_running = False
        self.set_i0 = QCheckBox("Set I0")
        self.set_i0.setToolTip("Tick, then click a map cell to use it as I0 (or right-click a cell)")
        self.auto_i0_btn = QPushButton("Auto I0")
        self.auto_i0_btn.setToolTip("I0 = centre of the brightest 3x3 block of ROI sums")
        self.auto_i0_btn.clicked.connect(self.auto_i0)
        show.addWidget(self.set_i0)
        show.addWidget(self.auto_i0_btn)
        # Default I0 is sample-specific: the centre of this map's brightest 3x3 block.
        # Optional: I0 from the Background position (beamstop in, i0_seconds), via 'Measure I0 here'.
        self.i0_bg = None
        self.i0_from_bg = QCheckBox("I0 from BG")
        self.i0_from_bg.setChecked(False)
        self.i0_from_bg.setToolTip(
            "Ticked: T % = (ROI / exposure) / I0, with I0 the ROI counts per second measured with "
            "'Measure I0 here' (beamstop in). Unticked (default): I0 is this map's brightest 3x3 "
            "centre cell (or a hand-picked cell)."
        )
        self.i0_from_bg.toggled.connect(lambda _on: (self._rebuild_transmission(), self.redraw()))
        show.addWidget(self.i0_from_bg)
        self.measure_i0_btn = QPushButton("Measure I0 here")
        self.measure_i0_btn.setToolTip(
            "Beamstop in, sum frames for i0_seconds (setup, default 10 s) at the stage position, "
            "ROI counts per second as I0. Use with the Background position at the detector."
        )
        self.measure_i0_btn.clicked.connect(self.start_measure_i0)
        show.addWidget(self.measure_i0_btn)
        # Background at this map's I0 cell (setup background_source "map", the default).
        self.map_bg = None
        self.collect_bg_btn = QPushButton("Collect BG at I0")
        self.collect_bg_btn.setToolTip(
            "After a map: go to its I0 cell (most open part), beamstop out, collect map_background_seconds "
            "(setup, default the sample point time) as counts/s. Used for BG correction when the setup's "
            "background_source is 'map' (default). Scan Disk does this for every sample."
        )
        self.collect_bg_btn.clicked.connect(self.start_collect_map_background)
        show.addWidget(self.collect_bg_btn)
        self._thresh_label = QLabel("sum≥")
        show.addWidget(self._thresh_label)
        self.thresh = self._spin(show, "", 20000.0, step=100.0, decimals=0)  # Find sides: beam blocked below this ROI sum
        self.thresh.setToolTip("Find sides: edge where the ROI sum (beamstop out, find_sides_exposure_s, default 0.1 s) drops below this")
        show.addWidget(self.scan_points_btn)
        show.addWidget(self.points_btn)
        self.edit_points = QCheckBox("Edit points")
        self.edit_points.setToolTip(
            "Tick, then click a map cell to add a point there, or click a point to remove it. "
            "Untick to go back to click = move the stage."
        )
        show.addWidget(self.edit_points)
        show.addWidget(self.scan_disk_btn)
        self.redo_btn = QPushButton("Redo sample…")
        self.redo_btn.setToolTip(
            "After a Scan Disk: click a sample on the disk (its saved map shows), then redo it: "
            "keep this map or map again, pick the points, measure. The old scan is kept and marked "
            "'bad scan'; nothing is overwritten."
        )
        self.redo_btn.clicked.connect(self.start_redo)
        show.addWidget(self.redo_btn)
        self.redo_target = None   # the saved sample shown (for Redo sample)
        self._redo = None
        self.disk_viewer_btn = QPushButton("Data Viewer")
        self.disk_viewer_btn.setToolTip("Open a saved disk: maps, points, I(q) and technical scans")
        self.disk_viewer_btn.clicked.connect(self.open_disk_viewer)
        show.addWidget(self.disk_viewer_btn)
        show.addWidget(self.detector_btn)
        show.addStretch(1)
        root.addLayout(show)

        progress_row = QHBoxLayout()
        progress_row.setSpacing(4)
        self.progress = QProgressBar()
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(14)
        self.progress_label = QLabel("")
        self.progress_label.setMinimumWidth(72)
        self.status = QLabel("No map yet")
        self.status.setWordWrap(False)
        # Never let a long message widen the panel: the label takes the space it is given
        # and the full text is in the tooltip.
        self.status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.status.setMinimumWidth(50)
        self.i0_label = QLabel(self._i0_text())
        self.i0_label.setWordWrap(False)
        # Same as the status line: long I0 text never widens the panel (full text in the tooltip).
        self.i0_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.i0_label.setMinimumWidth(50)
        progress_row.addWidget(self.progress, 2)
        progress_row.addWidget(self.progress_label)
        progress_row.addWidget(self.status, 2)
        progress_row.addWidget(self.i0_label, 2)
        root.addLayout(progress_row)

        self.figure = Figure(figsize=(6.4, 5.2), dpi=100)
        self.figure.subplots_adjust(left=0.08, right=0.90, bottom=0.08, top=0.94)
        self.canvas = FigureCanvasQTAgg(self.figure)
        self.canvas.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.canvas.setMinimumHeight(280)
        self.ax = self.figure.add_subplot(111)
        self.ax.set_position(MAP_AXES_RECT)
        self.ax.set_axis_off()
        self.ax.text(0.5, 0.5, "No map yet", ha="center", va="center", transform=self.ax.transAxes)
        body = QHBoxLayout()
        body.setSpacing(6)
        body.addWidget(self.canvas, 1)
        self.stage_panel = self._build_stage_panel()
        body.addWidget(self.stage_panel)
        root.addLayout(body, 1)
        self.canvas.mpl_connect("button_press_event", self._on_map_click)

        self._ui_timer = QTimer(self)
        self._ui_timer.timeout.connect(self._drain_status)
        self._ui_timer.start(200)
        self._pending_status = None
        self._pending_sides = None
        self._log_queue = queue.Queue()
        self._sides_events = queue.Queue()
        self.sides_dialog = None
        self._map_dirty = False
        self._cursor = None
        self._pending_progress = None
        self._frame_clock = None
        self._cbar = None
        self.detector_window = None
        self._operator_then_map = False
        self._operator_sides_ready = False
        self._operator_sides_failed = False
        self._find_sides_silent = False
        self._apply_operator_map()

    def _motor_settings(self):
        config = getattr(self.owner, "config", None)
        block = {}
        if isinstance(config, dict):
            raw = config.get("degree_motor")
            if isinstance(raw, dict):
                block = raw
        def _number(key, default):
            try:
                value = float(block.get(key, default))
            except (TypeError, ValueError):
                return default
            return value if value > 0 else default

        axis = str(block.get("axis", MOTOR_AXIS) or MOTOR_AXIS).upper()[:1] or MOTOR_AXIS
        invert_raw = block.get("invert_direction", True)
        if isinstance(invert_raw, str):
            invert_direction = invert_raw.strip().lower() not in {"0", "false", "off", "no"}
        else:
            invert_direction = bool(invert_raw)
        return {
            "port": str(block.get("port", "COM12")),
            "baud": int(block.get("baud", MOTOR_BAUD)),
            "current_ma": _number("current_ma", MOTOR_CURRENT),
            "speed_deg_s": _number("speed_deg_s", 10.0),
            "home_speed_deg_s": _number("home_speed_deg_s", 10.0),
            "accel_deg_s2": _number("accel_deg_s2", MOTOR_ACCEL),
            "axis": axis,
            # Must match Marlin M92 for this axis (Z = 200 at µ8 on the rotation board).
            "steps_per_mm": _number("steps_per_mm", MOTOR_STEPS_PER_MM),
            "microsteps": int(_number("microsteps", float(MOTOR_MICROSTEPS))),
            "invert_direction": invert_direction,
        }

    def _home_settings(self):
        """Search step and level tolerance for rotation home, from degree_motor in setup."""
        config = getattr(self.owner, "config", None)
        block = {}
        if isinstance(config, dict):
            raw = config.get("degree_motor")
            if isinstance(raw, dict):
                block = raw
        try:
            step = float(block.get("home_step_deg", 10.0))
        except (TypeError, ValueError):
            step = 10.0
        try:
            threshold = float(block.get("home_threshold_deg", HOME_THRESHOLD_DEG))
        except (TypeError, ValueError):
            threshold = HOME_THRESHOLD_DEG
        if step <= 0:
            step = 10.0
        if threshold <= 0:
            threshold = HOME_THRESHOLD_DEG
        return step, threshold

    def _detector_offset(self):
        """Degrees from the camera position to the detector position, from degree_motor in setup."""
        config = getattr(self.owner, "config", None)
        block = config.get("degree_motor") if isinstance(config, dict) else None
        if not isinstance(block, dict):
            block = {}
        try:
            return float(block.get("detector_offset_deg", DETECTOR_OFFSET_DEG))
        except (TypeError, ValueError):
            return DETECTOR_OFFSET_DEG

    def _degree_motor_block(self):
        config = getattr(self.owner, "config", None)
        block = config.get("degree_motor") if isinstance(config, dict) else None
        return block if isinstance(block, dict) else {}

    def _rotation_positive_only(self):
        """If True, only the + direction is used (setup degree_motor.positive_only, default True)."""
        raw = self._degree_motor_block().get("positive_only", True)
        if isinstance(raw, str):
            return raw.strip().lower() in ("1", "true", "yes", "on")
        return bool(raw)

    def _refresh_rotation_direction_ui(self):
        minus = getattr(self, "rot_minus", None)
        if minus is None:
            return
        only_pos = self._rotation_positive_only()
        minus.setEnabled(not only_pos)
        if only_pos:
            minus.setToolTip(
                "Disabled: degree_motor.positive_only is on (only + direction moves)."
            )
        else:
            minus.setToolTip("Jog rotation in the − direction.")

    def _stage_spin(self, value, step=0.1):
        box = QDoubleSpinBox()
        box.setRange(-20.0, 20.0)
        box.setDecimals(3)
        box.setSingleStep(step)
        box.setValue(float(value))
        box.setMaximumWidth(72)
        return box

    def _axis_block(self, layout, name, jog_default):
        pos = QLabel("%s  —.—— mm" % name)
        layout.addWidget(pos)
        go = QHBoxLayout()
        go.setSpacing(2)
        go_label = QLabel("Go")
        go.addWidget(go_label)
        target = self._stage_spin(0.0)
        go.addWidget(target)
        move = QPushButton("Move")
        go.addWidget(move)
        layout.addLayout(go)
        jog_row = QHBoxLayout()
        jog_row.setSpacing(2)
        jog_label = QLabel("Jog")
        jog_row.addWidget(jog_label)
        jog = self._stage_spin(jog_default)
        jog_row.addWidget(jog)
        minus = QPushButton("−")
        plus = QPushButton("+")
        minus.setMaximumWidth(28)
        plus.setMaximumWidth(28)
        jog_row.addWidget(minus)
        jog_row.addWidget(plus)
        layout.addLayout(jog_row)
        home = QPushButton("Home %s" % name)
        home.setToolTip("Home the %s stage only; the other axis stays where it is." % name)
        enable = QPushButton("Enable %s" % name)
        enable.setToolTip("Switch the %s drive back on (e.g. after it dropped out or faulted)." % name)
        buttons = QHBoxLayout()
        buttons.setSpacing(2)
        buttons.addWidget(home)
        buttons.addWidget(enable)
        layout.addLayout(buttons)
        axis = name.lower()
        enable.clicked.connect(lambda _checked=False, which=axis: self._enable_one_axis(which))
        move.clicked.connect(lambda _checked=False, which=axis: self._move_named_axis(which))
        minus.clicked.connect(lambda _checked=False, which=axis: self._jog_named_axis(which, -1))
        plus.clicked.connect(lambda _checked=False, which=axis: self._jog_named_axis(which, 1))
        home.clicked.connect(lambda _checked=False, which=axis: self._home_one_axis(which))
        return pos, target, jog, [jog_label, jog, minus, plus, home, enable], [go_label, target, move]

    def _build_stage_panel(self):
        panel = QWidget()
        if operator_mode():
            layout = QHBoxLayout(panel)
            layout.setAlignment(Qt.AlignVCenter)
        else:
            panel.setFixedWidth(176)
            layout = QVBoxLayout(panel)
        layout.setContentsMargins(4, 0, 0, 0)
        layout.setSpacing(3)
        self.stage_x_pos, self.x_target, self.x_jog, x_hide, x_entry = self._axis_block(layout, "X", 0.1)
        layout.addSpacing(8)
        self.stage_y_pos, self.y_target, self.y_jog, y_hide, y_entry = self._axis_block(layout, "Y", 0.5)
        layout.addSpacing(8)
        self._move_both_caption = QLabel("Move both")
        layout.addWidget(self._move_both_caption)
        both_x = QHBoxLayout()
        both_x.setSpacing(2)
        self._both_x_caption = QLabel("X")
        both_x.addWidget(self._both_x_caption)
        self.both_x = self._stage_spin(0.0)
        both_x.addWidget(self.both_x)
        layout.addLayout(both_x)
        both_y = QHBoxLayout()
        both_y.setSpacing(2)
        self._both_y_caption = QLabel("Y")
        both_y.addWidget(self._both_y_caption)
        self.both_y = self._stage_spin(0.0)
        both_y.addWidget(self.both_y)
        layout.addLayout(both_y)
        actions = QHBoxLayout()
        actions.setSpacing(2)
        self._both_go = QPushButton("Go")
        self._both_go.clicked.connect(self._move_both_axes)
        stop = QPushButton("Stop")
        stop.clicked.connect(self._stop_stage_motion)
        actions.addWidget(self._both_go)
        actions.addWidget(stop)
        layout.addLayout(actions)
        layout.addSpacing(8)
        layout.addWidget(QLabel("Rotation"))
        rotate = QHBoxLayout()
        rotate.setSpacing(2)
        self.motor_deg = QDoubleSpinBox()
        self.motor_deg.setRange(0.1, 180.0)
        self.motor_deg.setDecimals(1)
        self.motor_deg.setSingleStep(1.0)
        self.motor_deg.setValue(float(MOTOR_DEG))
        self.motor_deg.setSuffix("°")
        self.motor_deg.setMaximumWidth(72)
        self._rotate_row = rotate
        rotate.addWidget(self.motor_deg)
        self.rot_minus = QPushButton("−")
        self.rot_plus = QPushButton("+")
        self.rot_minus.setMaximumWidth(28)
        self.rot_plus.setMaximumWidth(28)
        self.rot_minus.clicked.connect(lambda: self.jog_motor(-1))
        self.rot_plus.clicked.connect(lambda: self.jog_motor(1))
        rotate.addWidget(self.rot_minus)
        rotate.addWidget(self.rot_plus)
        self._refresh_rotation_direction_ui()
        layout.addLayout(rotate)
        rot_home = QPushButton("Home")
        rot_home.setToolTip("Turn until the red line is level in the camera (step and tolerance from degree_motor in setup).")
        rot_home.clicked.connect(lambda: self._home_rotation())
        layout.addWidget(rot_home)
        self.sample_disk = SampleDiskWidget(self._show_sample_image)
        self.sample_disk.pick_any = True  # click any position: it turns to the detector
        self.sample_disk.detector_offset_deg = self._detector_offset()
        layout.addWidget(self.sample_disk, 0, Qt.AlignVCenter)
        if operator_mode():
            self.homed_badge.setMinimumWidth(120)
            layout.addWidget(self.homed_badge, 0, Qt.AlignVCenter)
        self.rotation_deg = None
        self.sample_images = [None] * SAMPLE_COUNT
        self._sample_dirty = False
        self._pending_home_done = False
        self._sample_photos_running = False
        layout.addStretch(1)
        self._stage_moving = False
        self._rotation_homing = False
        self._operator_stage_hide = x_hide + y_hide + [
            self._move_both_caption,
            self._both_x_caption,
            self.both_x,
            self._both_y_caption,
            self.both_y,
            self._both_go,
        ]
        for widget in x_entry + y_entry + [
            self.stage_x_pos,
            self.stage_y_pos,
            self._move_both_caption,
            self._both_x_caption,
            self.both_x,
            self._both_y_caption,
            self.both_y,
            self._both_go,
            stop,
        ]:
            widget.hide()
        self._apply_operator_rotation()
        return panel

    def _apply_operator_map(self):
        """Hide the admin map controls. Live never hides them."""
        if not operator_mode():
            return
        for widget in (
            self.sides_btn,
            self.open_scattering_btn,
            self.save_tmap_btn,
            self.set_i0,
            self.auto_i0_btn,
            self.i0_from_bg,
            self.measure_i0_btn,
            self.collect_bg_btn,
            self._thresh_label,
            self.thresh,
            self.scan_points_btn,
            self.detector_btn,
            self.disk_viewer_btn,
            self.i0_badge,
            self.bg_badge,
            self.x0,
            self.x1,
            self.y0,
            self.y1,
            self.step,
            self.exposure,
            self.start_btn,
            self.redo_btn,
            self._mode_caption,
            self.mode_transmission,
            self.mode_scattering,
            self.stop_btn,
            self._show_caption,
            self.show_roi,
            self.show_t,
            self.map_range.low,
            self.map_range.high,
            self.points_btn,
            self.edit_points,
            self.status,
            self.i0_label,
            self.progress,
            self.progress_label,
        ):
            widget.hide()
        for caption in self.map_range.captions:
            caption.hide()
        for box in (self.x0, self.x1, self.y0, self.y1, self.step, self.exposure):
            caption = getattr(box, "_field_label", None)
            if caption is not None:
                caption.hide()
        for widget in getattr(self, "_operator_stage_hide", ()):
            widget.hide()
        from difra.gui.main_window_ext.technical.operator_style import (
            apply_operator_chrome,
            space_layouts,
        )
        self.status.setObjectName("operatorStatus")
        under_map = QHBoxLayout()
        under_map.setSpacing(6)
        under_map.addWidget(self.map_cmap)
        under_map.addStretch(1)
        self.layout().addLayout(under_map)
        from difra.gui.main_window_ext.technical.operator_style import paint_plot

        paint_plot(self.figure, self.ax)
        apply_operator_chrome(self)
        space_layouts(self)

    def _apply_operator_rotation(self):
        """Arrows step one place. The degree box and −/+ stay in Live."""
        if not operator_mode():
            return
        self.motor_deg.hide()
        self.rot_minus.hide()
        self.rot_plus.hide()
        self.rot_prev = QPushButton("←")
        self.rot_next = QPushButton("→")
        self.rot_prev.setMaximumWidth(36)
        self.rot_next.setMaximumWidth(36)
        step = SAMPLE_STEP_DEG
        self.rot_prev.setToolTip("Previous place (%.3f deg)" % step)
        self.rot_next.setToolTip("Next place (%.3f deg)" % step)
        self.rot_prev.clicked.connect(lambda: self.step_place(-1))
        self.rot_next.clicked.connect(lambda: self.step_place(1))
        self._rotate_row.insertWidget(0, self.rot_prev)
        self._rotate_row.addWidget(self.rot_next)

    def _stage_busy(self):
        return bool(self._busy or getattr(self, "_stage_moving", False))

    def _stage_to_start(self, why=""):
        """XY stage to the start-up position (setup stage_start_mm), in the background."""
        from difra.gui.main_window_ext.technical.distance_settings import stage_start

        x_mm, y_mm = stage_start(getattr(self.owner, "config", None))
        self._run_stage(
            lambda: move_xy(self.owner, x_mm, y_mm),
            "%sStage at the start position X %.3f Y %.3f" % (("%s: " % why) if why else "", x_mm, y_mm),
        )

    def stage_to_start_now(self, why=""):
        """Blocking (worker thread): XY stage to the start-up position (setup stage_start_mm).
        True when it got there; a failed move is reported, not raised."""
        from difra.gui.main_window_ext.technical.distance_settings import stage_start

        x_mm, y_mm = stage_start(getattr(self.owner, "config", None))
        prefix = ("%s: " % why) if why else ""
        self._set_status("%sstage to the start position X %.3f Y %.3f" % (prefix, x_mm, y_mm))
        try:
            move_xy(self.owner, x_mm, y_mm)
        except Exception as exc:
            self._set_status("%sstage move to the start position failed: %s" % (prefix, exc))
            return False
        self._set_status("%sstage at the start position X %.3f Y %.3f" % (prefix, x_mm, y_mm))
        return True

    def _run_stage(self, work, note):
        if self._stage_busy():
            self._set_status("Stage is already moving")
            return
        self._stage_moving = True

        def runner():
            try:
                work()
                self._set_status(note)
            except Exception as exc:
                self._set_status("Stage move failed: %s" % exc)
            finally:
                self._stage_moving = False

        threading.Thread(target=runner, name="map-stage-jog", daemon=True).start()

    def _read_stage_xy(self):
        return read_xy(self.owner)

    def _move_named_axis(self, axis):
        try:
            x_now, y_now = self._read_stage_xy()
        except Exception as exc:
            self._set_status("Stage move failed: %s" % exc)
            return
        if axis == "x":
            target = float(self.x_target.value())
            self._run_stage(
                lambda: move_xy(self.owner, target, y_now),
                "Moved X to %.3f mm" % target,
            )
        else:
            target = float(self.y_target.value())
            self._run_stage(
                lambda: move_xy(self.owner, x_now, target),
                "Moved Y to %.3f mm" % target,
            )

    def _jog_named_axis(self, axis, sign):
        try:
            x_now, y_now = self._read_stage_xy()
        except Exception as exc:
            self._set_status("Stage move failed: %s" % exc)
            return
        if axis == "x":
            step = abs(float(self.x_jog.value())) * sign
            self._run_stage(
                lambda: move_xy(self.owner, x_now + step, y_now),
                "Jogged X by %.3f mm" % step,
            )
        else:
            step = abs(float(self.y_jog.value())) * sign
            self._run_stage(
                lambda: move_xy(self.owner, x_now, y_now + step),
                "Jogged Y by %.3f mm" % step,
            )

    def _move_both_axes(self):
        x_mm = float(self.both_x.value())
        y_mm = float(self.both_y.value())
        self._run_stage(
            lambda: move_xy(self.owner, x_mm, y_mm),
            "Moved to X=%.3f Y=%.3f" % (x_mm, y_mm),
        )

    def _home_stage(self):
        client = getattr(self.owner, "hardware_client", None)
        home = getattr(client, "home", None)
        if not callable(home):
            self._set_status("Stage home is not available")
            return
        self._run_stage(lambda: home(timeout_s=45), "Homed the stage")

    def _home_one_axis(self, axis):
        self._run_stage(
            lambda: home_axis(self.owner, axis, timeout_s=45),
            "Homed %s (the other axis did not move)" % axis.upper(),
        )

    def _enable_one_axis(self, axis):
        """Not blocked by a running move: enabling is what a stuck drive needs."""

        def work():
            try:
                enabled = enable_axis(self.owner, axis)
            except Exception as exc:
                self._set_status("Enable %s failed: %s" % (axis.upper(), exc))
                return
            if enabled is None:
                self._set_status("Enable %s sent (drive state not reported)" % axis.upper())
            else:
                self._set_status("%s drive enabled" % axis.upper())

        self._set_status("Enabling the %s drive…" % axis.upper())
        threading.Thread(target=work, name="stage-enable-%s" % axis, daemon=True).start()

    def _stop_stage_motion(self):
        self._abort = True
        stop_stage(self.owner)
        self._set_status("Stage stop sent")

    def _poll_stage_position(self):
        if self._stage_busy():
            return
        try:
            x_mm, y_mm = self._read_stage_xy()
        except Exception:
            return
        self.stage_x_pos.setText("X  %.3f mm" % x_mm)
        self.stage_y_pos.setText("Y  %.3f mm" % y_mm)

    def _spin(self, layout, label, value, step=0.1, decimals=2):
        caption = None
        if label:
            caption = QLabel(label)
            layout.addWidget(caption)
        box = QDoubleSpinBox()
        box._field_label = caption
        box.setRange(-20.0, 100000.0)
        box.setDecimals(decimals)
        box.setSingleStep(step)
        box.setValue(float(value))
        box.setMaximumWidth(78)
        layout.addWidget(box)
        return box

    def _set_status(self, text):
        text = str(text)
        logger.info(text)
        text = short_message(text)
        self._pending_status = text
        self._log_queue.put(text)

    def _start_frame_clock(self, title, total, per):
        """GUI or worker: a long grab is starting. The status timer draws the countdown."""
        self._frame_clock = {
            "title": str(title),
            "done": 0,
            "total": max(int(total), 1),
            "per": float(per) if per else 0.1,
            "marked": time.time(),
        }

    def _note_frame_clock(self, done, total, per, remaining=None):
        """Worker: one group of frames finished. `remaining` is unused; the timer counts it down."""
        del remaining
        clock = self._frame_clock
        title = clock.get("title") if isinstance(clock, dict) else "Scan"
        self._frame_clock = {
            "title": title or "Scan",
            "done": int(done),
            "total": max(int(total), 1),
            "per": float(per),
            "marked": time.time(),
        }

    def _stop_frame_clock(self):
        self._frame_clock = None
        scan = getattr(self, "_scan_disk", None)
        dialog = getattr(scan, "dialog", None) if scan is not None else None
        if dialog is not None:
            scan.post(lambda: dialog.progress.setText(""))

    def _show_frame_clock(self):
        """GUI thread: countdown from the measured time per frame."""
        clock = self._frame_clock
        if not isinstance(clock, dict):
            return
        from difra.gui.main_window_ext.technical.map_stage import frame_progress_text

        text = frame_progress_text(
            clock.get("title") or "Scan",
            clock.get("done") or 0,
            clock.get("total") or 1,
            clock.get("per") or 0.1,
            clock.get("marked") or time.time(),
        )
        shown = short_message(text)
        self.status.setText(shown)
        self.status.setToolTip(shown)
        scan = getattr(self, "_scan_disk", None)
        dialog = getattr(scan, "dialog", None) if scan is not None else None
        if dialog is not None:
            dialog.progress.setText(text)

    BADGE_STYLE = (
        "QLabel { background: %s; color: white; border-radius: 9px; padding: 3px 10px; font-weight: bold; }"
    )

    def _update_badges(self):
        """Green when done, grey when not; amber when an I0 is collected but switched off."""
        homed = self.rotation_deg is not None
        if self._using_bg_i0():
            i0_state = "used"
        elif getattr(self, "i0_bg", None):
            i0_state = "off"
        else:
            i0_state = "none"
        from difra.gui.main_window_ext.technical.map_background import background_source

        source = background_source(getattr(self.owner, "config", None))
        map_bg = getattr(self, "map_bg", None)
        state = (homed, None if not homed else round(float(self.rotation_deg), 1), i0_state,
                 (self.i0_bg or {}).get("time") if getattr(self, "i0_bg", None) else None,
                 source, (map_bg or {}).get("time"))
        if state == self._badge_state:
            return
        self._badge_state = state
        if source == "map" and map_bg:
            self.bg_badge.setText("✔ BG from map  (%g s)" % map_bg["seconds"])
            self.bg_badge.setStyleSheet(self.BADGE_STYLE % "#1e8e3e")
            self.bg_badge.setToolTip(
                "BG correction uses the background collected at this map's I0 cell X %.2f Y %.2f, beamstop out, %s."
                % (map_bg["x_mm"], map_bg["y_mm"], map_bg["time"])
            )
        elif source == "map":
            self.bg_badge.setText("BG: technical (no map BG)")
            self.bg_badge.setStyleSheet(self.BADGE_STYLE % "#c77700")
            self.bg_badge.setToolTip(
                "Setup background_source is 'map' but this map has no background yet: 'Collect BG at I0' "
                "(Scan Disk does it per sample). Until then BG correction uses the technical BACKGROUND."
            )
        else:
            self.bg_badge.setText("BG: technical")
            self.bg_badge.setStyleSheet(self.BADGE_STYLE % "#1e8e3e")
            self.bg_badge.setToolTip("Setup background_source is 'technical': BG correction uses the technical BACKGROUND.")
        if homed:
            self.homed_badge.setText("✔ Homed  (%.1f°)" % float(self.rotation_deg))
            self.homed_badge.setStyleSheet(self.BADGE_STYLE % "#1e8e3e")
            self.homed_badge.setToolTip("Rotation homed on the red line; now %.1f deg from home." % float(self.rotation_deg))
        else:
            self.homed_badge.setText("✖ Not homed")
            self.homed_badge.setStyleSheet(self.BADGE_STYLE % "#8a8a8a")
            self.homed_badge.setToolTip("Rotation not homed: press Home (Scan Disk homes it too).")
        if i0_state == "none":
            self.i0_badge.setText("✖ No I0")
            self.i0_badge.setStyleSheet(self.BADGE_STYLE % "#8a8a8a")
            self.i0_badge.setToolTip("No Background I0 yet: Scan Disk measures it after homing, or use 'Measure I0 here'.")
        else:
            i0 = self.i0_bg
            text = "%.4g ROI/s, %s" % (i0["rate"], str(i0["time"])[11:16])
            if i0_state == "used":
                self.i0_badge.setText("✔ I0 collected  (%s)" % text)
                self.i0_badge.setStyleSheet(self.BADGE_STYLE % "#1e8e3e")
            else:
                self.i0_badge.setText("I0 collected, not used")
                self.i0_badge.setStyleSheet(self.BADGE_STYLE % "#c77700")
            self.i0_badge.setToolTip(
                "I0 = %.5g ROI counts/s from %s: %g s (%d frames), beamstop in, at X %.2f Y %.2f, %s.%s"
                % (i0["rate"], i0["label"], i0["seconds"], i0["frames"], i0["x_mm"], i0["y_mm"], i0["time"],
                   "" if i0_state == "used" else "  'I0 from BG' is unticked, so T % uses the map's I0.")
            )

    def _drain_status(self):
        self._update_badges()
        self._poll_stage_position()
        if getattr(self, "_redraw_requested", False):
            # A worker thread (e.g. the I0 measurement) changed T: redraw on the GUI thread.
            self._redraw_requested = False
            self.redraw()
            self.i0_label.setText(self._i0_text())
            self.i0_label.setToolTip(self._i0_text())
        while True:
            try:
                event = self._sides_events.get_nowait()
            except queue.Empty:
                break
            sink = getattr(self, "_sides_sink", None)
            if callable(sink):
                sink(event)  # Scan Disk shows Find sides in its own window
            elif self.sides_dialog is not None and not self._find_sides_silent:
                self.sides_dialog.apply(event)
        self.sample_disk.set_position(self.rotation_deg)
        if self._sample_dirty:
            self._sample_dirty = False
            self.sample_disk.set_available(image is not None for image in self.sample_images)
            refresh = getattr(self.owner, "refresh_sample_images", None)
            if callable(refresh):
                refresh()  # the Images gallery fills in while photos are taken
        if self._pending_home_done:
            self._pending_home_done = False
            self._ask_sample_photos()
        if getattr(self, "_pending_startup_home", False):
            self._pending_startup_home = False
            self._home_rotation(ask_photos=False)
        if self._pending_sides is not None:
            sides = self._pending_sides
            self._pending_sides = None
            self._apply_sides(sides)
            if self._operator_then_map:
                self._operator_then_map = False
                self._find_sides_silent = False
                self._operator_sides_ready = True
                QTimer.singleShot(0, self.start_map)
        if self._operator_sides_failed:
            self._operator_sides_failed = False
            self._operator_then_map = False
            self._find_sides_silent = False
        if self._pending_status is not None:
            self.status.setText(self._pending_status)
            self.status.setToolTip(self._pending_status)
            self._pending_status = None
            self._map_dirty = True
        self._show_frame_clock()
        if self._map_dirty:
            self._map_dirty = False
            self.redraw()
        if self._scattering_dirty:
            self._scattering_dirty = False
            window = getattr(self, "scattering_window", None)
            if window is not None:
                try:
                    window.refresh()
                except Exception:
                    logger.exception("Scattering map refresh failed")
        self._drain_progress_and_log()

    def _apply_sides(self, sides):
        """GUI thread: map range and step from a Find sides result, and an empty map."""
        self.sides = sides
        self.x0.setValue(sides["left"])
        self.x1.setValue(sides["right"])
        self.y0.setValue(sides["bottom"])
        self.y1.setValue(sides["top"])
        span = max(abs(sides["right"] - sides["left"]), abs(sides["top"] - sides["bottom"]))
        if span > 10.0:
            step = 1.0
            note = "Map step 1 mm  (larger side %.3f mm is over 10 mm)" % span
        else:
            step = nice_step(span / MAP_STEPS_ACROSS)
            note = None if step is None else (
                "Map step %.3g mm  (larger side %.3f mm / %d, rounded down)" % (step, span, MAP_STEPS_ACROSS)
            )
        if step is not None:
            self.step.setValue(step)
            self._set_status(note)
            self._sides_say("step", note)
        self._arm_empty_map(
            self._axis(sides["left"], sides["right"], self.step.value()),
            self._axis(sides["bottom"], sides["top"], self.step.value()),
        )

    def _drain_progress_and_log(self):
        if self._pending_progress is not None:
            done, total = self._pending_progress
            self._pending_progress = None
            self.progress.setRange(0, max(int(total), 1))
            self.progress.setValue(int(done))
            self.progress_label.setText("%d / %d" % (int(done), int(total)))
        append = getattr(self.owner, "_append_measurement_log", None)
        while True:
            try:
                line = self._log_queue.get_nowait()
            except queue.Empty:
                break
            if callable(append):
                append(line)

    def open_detector(self):
        show = getattr(self.owner, "show_left_detector", None)
        if callable(show):
            show()
            return
        if self.detector_window is None:
            from difra.gui.main_window_ext.technical.detector_view_window import (
                DetectorViewWindow,
            )

            self.detector_window = DetectorViewWindow(self)
        self.detector_window.show()
        self.detector_window.raise_()
        self.detector_window.activateWindow()
        self.detector_window.start_live()

    def show_detector_frame(self, image, note="", exposure=None):
        window = self.detector_window
        if window is None or not window.isVisible():
            return
        window.show_frame(image, note, exposure=exposure)

    def open_disk_viewer(self):
        from difra.gui.main_window_ext.technical.disk_viewer import open_disk_viewer

        window = open_disk_viewer(self.owner)
        if window.index is None:
            window.choose_disk()

    def start_redo(self):
        from difra.gui.main_window_ext.technical.redo_sample import RedoSample

        if self._redo is None:
            self._redo = RedoSample(self)
        self._redo.start()

    def set_points(self, points):
        """GUI thread: these points become the measurement points (map, owner list and the table)."""
        self.scan_points = [dict(p) for p in points]
        self.owner.transmission_scan_points = list(self.scan_points)
        self._write_zone_points(self.scan_points)
        self._map_dirty = True
        self.redraw()

    def _toggle_point(self, iy, ix):
        """Edit points: add a point at this cell, or remove the point that is there."""
        x = float(self.scan_xs[ix])
        y = float(self.scan_ys[iy])
        xs = np.asarray(self.scan_xs, dtype=float)
        half = 0.5 * (abs(float(xs[1] - xs[0])) if xs.size > 1 else 0.1)
        kept = [p for p in self.scan_points if not (abs(p["x"] - x) <= half and abs(p["y"] - y) <= half)]
        if len(kept) < len(self.scan_points):
            self.set_points(kept)
            self._set_status("Point removed at X=%.3f Y=%.3f (%d point(s))" % (x, y, len(kept)))
            return
        if self.roi is None or not np.isfinite(self.roi[iy, ix]):
            self._set_status("X=%.3f Y=%.3f was not mapped: no point added" % (x, y))
            return
        self._rebuild_transmission(refresh=False)
        t = float(self.transmission[iy, ix]) if self.transmission is not None else float("nan")
        var = local_variance(self.transmission)[iy, ix] if self.transmission is not None else float("nan")
        kept.append({
            "x": x,
            "y": y,
            "t": t,
            "target": float("nan"),
            "var": float(var) if np.isfinite(var) else None,
            "std": float(np.sqrt(var)) if np.isfinite(var) else None,
            "score": None,
            "how": "by hand",
        })
        self.set_points(kept)
        circle = self._map_circle()
        outside = circle is not None and np.hypot(x - circle[0], y - circle[1]) > circle[2] + 1e-9
        self._set_status(
            "Point %d added at X=%.3f Y=%.3f, T %.1f %%%s"
            % (len(kept), x, y, t, "  (outside the mapped area)" if outside else "")
        )

    def start_scan_disk(self):
        from difra.gui.main_window_ext.technical.scan_disk import ScanDisk

        if self._scan_disk is None:
            self._scan_disk = ScanDisk(self.owner, self)
        self._scan_disk.start()

    def stop_work(self):
        self._abort = True
        stop_stage(self.owner)
        self._set_status("Stopping")

    def _set_map_mode(self, mode):
        mode = "scattering" if mode == "scattering" else "transmission"
        previous = self.map_mode
        self.map_mode = mode
        if mode == "scattering":
            if previous != "scattering":
                self._exposure_before_scattering = float(self.exposure.value())
            self.exposure.setValue(1.0)
            self.mode_scattering.setChecked(True)
        else:
            self.mode_transmission.setChecked(True)
            if previous == "scattering" and self._exposure_before_scattering is not None:
                self.exposure.setValue(float(self._exposure_before_scattering))
            else:
                from difra.gui.main_window_ext.technical.distance_settings import map_exposure_s
                self.exposure.setValue(map_exposure_s(getattr(self.owner, "config", None)))

    def open_scattering_viewer(self):
        from difra.gui.main_window_ext.technical.scattering_map_window import ScatteringMapWindow

        if self.scattering_window is None:
            self.scattering_window = ScatteringMapWindow(self, parent=None)
            self.scattering_window.setAttribute(Qt.WA_DeleteOnClose, False)
        self.scattering_window.show()
        self.scattering_window.raise_()
        self.scattering_window.activateWindow()
        self.scattering_window.refresh()
        return self.scattering_window

    def save_transmission_map(self):
        """Write the current T % map into the open sample session (Start Map / remaps)."""
        from difra.gui.main_window_ext.technical.point_extras import write_transmission_map

        if self.roi is None or self.scan_xs is None or self.scan_ys is None:
            QMessageBox.information(
                self, "Transmission map",
                "No transmission map to save yet.\nRun Start map (Transmission) first.",
            )
            return
        manager = getattr(self.owner, "session_manager", None)
        if manager is None or not manager.is_session_active():
            QMessageBox.information(
                self, "Transmission map",
                "No open sample session.\nOpen or start a sample session, then Save T% map.",
            )
            return
        try:
            path = write_transmission_map(self.owner, self)
        except Exception as exc:
            QMessageBox.warning(self, "Transmission map", "Could not save:\n%s" % short_message(exc))
            return
        if path is None:
            QMessageBox.information(
                self, "Transmission map",
                "Nothing was written (no session or no map data).",
            )
            return
        if self.map_label and self.map_label.endswith("(new map, not saved)"):
            self.map_label = self.map_label.replace(" (new map, not saved)", " (saved)")
            self.redraw()
        session = getattr(manager, "session_path", None)
        QMessageBox.information(
            self, "Transmission map",
            "Saved transmission %% map to session:\n%s\n\n%s"
            % (session or "(session)", path),
        )
        self._set_status("Transmission map saved to session")

    def _prepare_scattering_cubes(self):
        """Allocate NaN I(q) cubes from PONI q-edges so the viewer can open immediately.

        q range and bin width follow the current working distance (2 cm vs 17 cm)
        and the PONIs loaded for that distance.
        """
        from difra.gui.main_window_ext.technical.point_extras import (
            _scattering_distance_cm,
            q_axis_for_alias,
        )

        if self.scan_xs is None or self.scan_ys is None:
            return False
        distance = _scattering_distance_cm(self.owner)
        self.scattering_distance_cm = distance
        q_p = q_axis_for_alias(self.owner, "PRIMARY", distance_cm=distance)
        q_s = q_axis_for_alias(self.owner, "SECONDARY", distance_cm=distance)
        if q_p is None or q_s is None:
            self._set_status("Scattering map needs PRIMARY and SECONDARY PONIs for this distance")
            return False
        ny, nx = int(self.scan_ys.size), int(self.scan_xs.size)
        self.q_primary = np.asarray(q_p, dtype=float)
        self.q_secondary = np.asarray(q_s, dtype=float)
        self.iq_primary = np.full((ny, nx, self.q_primary.size), np.nan, dtype=np.float32)
        self.iq_secondary = np.full((ny, nx, self.q_secondary.size), np.nan, dtype=np.float32)
        self._set_status(
            "Scattering cubes at %s cm  PRIMARY q=%.3g–%.3g  SECONDARY q=%.3g–%.3g nm^-1"
            % (
                "?" if distance is None else ("%g" % distance),
                float(self.q_primary[0]), float(self.q_primary[-1]),
                float(self.q_secondary[0]), float(self.q_secondary[-1]),
            )
        )
        return True

    def _default_map_save_path(self, scattering):
        """Suggested path in the Xena2 measurements folder, with a timestamped name."""
        from datetime import datetime

        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        kind = "scattering_map" if scattering else "transmission_map"
        config = getattr(getattr(self, "owner", None), "config", None)
        folder = None
        if isinstance(config, dict) and config.get("measurements_folder"):
            folder = Path(config["measurements_folder"])
        if folder is None:
            from difra.gui.main_window_ext.technical.disk_index import data_root

            folder = data_root(config) / "measurements"
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except Exception:
            folder = Path.home()
        return str(folder / ("%s_%s.h5" % (kind, stamp)))

    def _ask_map_save_path(self, scattering):
        """Ask where to save this map. None = user cancelled."""
        title = "Save scattering map as…" if scattering else "Save transmission map as…"
        start = self.map_save_path or self._default_map_save_path(scattering)
        path, _chosen = QFileDialog.getSaveFileName(
            self,
            title,
            start,
            "HDF5 (*.h5);;All files (*.*)",
        )
        if not path:
            return None
        if not str(path).lower().endswith((".h5", ".hdf5")):
            path = str(path) + ".h5"
        return str(Path(path))

    def _write_chosen_map_file(self, scattering=None):
        """Refresh the HDF5 chosen at Start map (and the live scattering copy)."""
        if scattering is None:
            scattering = self.map_mode == "scattering"
        path = getattr(self, "map_save_path", None)
        if not path:
            return None
        try:
            if scattering:
                from difra.gui.main_window_ext.technical.point_extras import (
                    scattering_live_path,
                    write_scattering_map_file,
                )

                written = write_scattering_map_file(path, self, owner=self.owner)
                # Keep the fixed live path in sync so the standalone viewer can watch it too.
                try:
                    write_scattering_map_file(scattering_live_path(), self, owner=self.owner)
                except Exception:
                    logger.debug("scattering live mirror skipped", exc_info=True)
                return written
            from difra.gui.main_window_ext.technical.point_extras import write_transmission_map_file

            return write_transmission_map_file(path, self, owner=self.owner)
        except Exception:
            logger.warning("Could not write map file %s", path, exc_info=True)
            return None

    def start_map(self):
        if self._busy:
            return
        if operator_mode() and not self._operator_sides_ready:
            self._operator_then_map = True
            self.start_find_sides(silent=True)
            return
        self._operator_sides_ready = False
        xs = self._axis(self.x0.value(), self.x1.value(), self.step.value())
        ys = self._axis(self.y0.value(), self.y1.value(), self.step.value())
        if xs.size == 0 or ys.size == 0:
            QMessageBox.warning(self, "Transmission map", "Set a positive step and a range.")
            return
        scattering = self.map_mode == "scattering"
        save_path = self._ask_map_save_path(scattering)
        if not save_path:
            return
        self.map_save_path = save_path
        self._abort = False
        self._busy = True
        points, seconds = self._prepare_map(xs, ys)
        if scattering:
            if not self._prepare_scattering_cubes():
                self._busy = False
                QMessageBox.warning(
                    self, "Scattering map",
                    "Could not build q axes from the PRIMARY/SECONDARY PONIs.",
                )
                return
            self.open_scattering_viewer()
        self._set_status("Saving map to %s" % save_path)
        threading.Thread(
            target=self._map_worker, args=(points, seconds, scattering), daemon=True,
        ).start()

    def _prepare_map(self, xs, ys):
        """GUI thread: empty map, spiral order and exposure for a map run."""
        self.map_seconds = max(float(self.exposure.value()), 0.001)
        self.map_bg = None  # a map background belongs to one map: a new map needs a new one
        self._beamstop_in_deg = self._selected_beamstop_angle()
        self._arm_empty_map(xs, ys)
        points = self._spiral_points(xs, ys)
        self.redraw()
        total = len(points)
        self._pending_progress = (0, total)
        self.progress.setRange(0, max(total, 1))
        self.progress.setValue(0)
        self.progress_label.setText("0 / %d" % total)
        return points, float(self.exposure.value())

    def _axis(self, lo, hi, step):
        step = abs(float(step))
        if step <= 0:
            return np.array([])
        lo, hi = (float(lo), float(hi)) if lo <= hi else (float(hi), float(lo))
        count = int(np.floor((hi - lo) / step + 1e-9)) + 1
        return lo + np.arange(count) * step

    def _arm_empty_map(self, xs, ys):
        xs = np.asarray(xs, dtype=float)
        ys = np.asarray(ys, dtype=float)
        if xs.size == 0 or ys.size == 0:
            return
        self.scan_xs = xs
        self.scan_ys = ys
        self.roi = np.full((ys.size, xs.size), np.nan)
        self.outside = np.full_like(self.roi, np.nan)
        self.transmission = None
        self.i0 = None
        # Scattering cubes are allocated again in _prepare_scattering_cubes for a scattering run.
        if self.map_mode != "scattering":
            self.iq_primary = None
            self.iq_secondary = None
            self.q_primary = None
            self.q_secondary = None
        if not self.i0_manual:
            self.bg_iy = None
            self.bg_ix = None
        self._cursor = None
        self.clear_points()  # points belong to the previous map
        # A new map while investigating a saved sample is never saved: say so in the title.
        if self._scan_disk_running:
            self.map_label = None
        elif self.map_label and not self.map_label.endswith("(new map, not saved)"):
            self.map_label = "%s (new map, not saved)" % self.map_label
        self._map_dirty = True

    def show_saved_map(self, session_path, label):
        """GUI thread: show a sample's saved map here for investigation. Nothing is written back.

        Click a cell to move there, or set a range and Start map; new data stays in this panel only.
        """
        if self._busy or self._scan_disk_running:
            self._set_status("Busy: wait for the map, Find sides or Scan Disk to finish")
            return False
        try:
            saved = read_saved_map(session_path)
        except Exception as exc:
            self._set_status("%s: could not read the saved map (%s)" % (label, short_message(exc)))
            return False
        if saved is None:
            self._set_status("%s: no transmission map stored" % label)
            return False
        xs, ys, roi, attrs = saved["xs"], saved["ys"], saved["roi"], saved["attrs"]
        if roi.shape != (ys.size, xs.size):
            self._set_status("%s: saved map has an unexpected shape" % label)
            return False
        self.i0_manual = False
        self.map_label = None
        self._arm_empty_map(xs, ys)
        self.map_label = "%s (saved)" % label
        self.roi = roi
        try:
            seconds = float(attrs.get("exposure_s", 0.0))
        except (TypeError, ValueError):
            seconds = 0.0
        self.map_seconds = seconds if seconds > 0 else None
        self.map_bg = None
        keys = ("left", "right", "bottom", "top", "cx", "cy")
        self.sides = (
            {k: float(attrs["sides_" + k]) for k in keys} if all("sides_" + k in attrs for k in keys) else None
        )
        if self.sides is not None:
            clipped = {
                name: True
                for name in ("left", "right", "bottom", "top")
                if attrs.get("sides_clipped_" + name)
            }
            if clipped:
                self.sides["clipped"] = clipped
        # Range and step match the saved grid, so a new (part) map lines up with it.
        if self.sides:
            self.x0.setValue(self.sides["left"])
            self.x1.setValue(self.sides["right"])
            self.y0.setValue(self.sides["bottom"])
            self.y1.setValue(self.sides["top"])
        if xs.size > 1:
            self.step.setValue(abs(float(xs[1] - xs[0])))
        if self.map_seconds:
            self.exposure.setValue(self.map_seconds)
        self.i0_from_bg.setChecked(False)
        # I0: the saved map cell (its brightest 3x3 centre), else the brightest 3x3 now.
        mode = str(attrs.get("i0_mode", ""))
        if "background" not in mode and "i0_x_mm" in attrs and "i0_y_mm" in attrs:
            self.bg_iy, self.bg_ix = self._nearest_cell(float(attrs["i0_x_mm"]), float(attrs["i0_y_mm"]))
            self.i0_manual = mode == "manual"
            self._rebuild_transmission()
        else:
            self._follow_max_roi_i0()
        self._map_dirty = True
        self.redraw()
        self._set_status(
            "%s: saved map shown. Click a cell to move there; new maps here are not saved." % label
        )
        return True

    def _saved_sample_at(self, index):
        """(session path, sample name, sample number) of the last disk's sample at disk position
        `index`, or (None, None, None)."""
        if self.disk_index_file is None:
            return None, None, None
        from difra.gui.main_window_ext.technical.disk_index import find_session, load_index
        from difra.gui.main_window_ext.technical.scan_disk import DISK_OFFSET

        disk = load_index(self.disk_index_file) or {}
        config = getattr(self.owner, "config", None)
        for key, record in (disk.get("samples") or {}).items():
            try:
                position = int(record.get("position", int(key) + DISK_OFFSET))
            except (TypeError, ValueError):
                continue
            if position == index:
                return find_session(config, record), record.get("sample") or "Sample_%s" % key, int(key)
        return None, None, None

    @staticmethod
    def _sides_geometry(left, right, bottom, top, clipped=None):
        """Centre and radius for the aperture circle; clipped sides are straight stage-limit edges.

        A clipped bottom/top uses the left–right span as the circle diameter and sits the
        circle against the found vertical edge, so the map is curved there and flat on the limit.
        """
        clipped = clipped or {}
        left, right = float(left), float(right)
        bottom, top = float(bottom), float(top)
        cx = 0.5 * (left + right)
        cy = 0.5 * (top + bottom)
        rx = 0.5 * abs(right - left)
        ry = 0.5 * abs(top - bottom)
        if clipped.get("bottom") and not clipped.get("top") and rx > 0:
            return cx, top - rx, rx
        if clipped.get("top") and not clipped.get("bottom") and rx > 0:
            return cx, bottom + rx, rx
        if clipped.get("left") and not clipped.get("right") and ry > 0:
            return right - ry, cy, ry
        if clipped.get("right") and not clipped.get("left") and ry > 0:
            return left + ry, cy, ry
        radius = 0.5 * (rx + ry)
        return cx, cy, radius

    def _sample_circle(self):
        """Lime aperture circle from the sides (straight stage-limit edges handled in geometry)."""
        sides = self.sides
        if not sides:
            return None
        try:
            cx, cy, radius = self._sides_geometry(
                sides["left"],
                sides["right"],
                sides["bottom"],
                sides["top"],
                sides.get("clipped"),
            )
        except (KeyError, TypeError, ValueError):
            return None
        if radius <= 0 or not np.isfinite(cx) or not np.isfinite(cy):
            return None
        return cx, cy, float(radius)

    def _map_pixel_mm(self, xs=None, ys=None):
        """One map pixel, in mm: the grid step, else the Step box."""
        for arr in (xs, ys, getattr(self, "scan_xs", None), getattr(self, "scan_ys", None)):
            if arr is None:
                continue
            values = np.asarray(arr, dtype=float).reshape(-1)
            if values.size > 1:
                step = abs(float(values[1] - values[0]))
                if step > 0 and np.isfinite(step):
                    return step
        try:
            step = abs(float(self.step.value()))
        except Exception:
            step = 0.0
        return step if step > 0 else MAP_INNER_MARGIN_MM

    def _map_circle(self, xs=None, ys=None):
        """The circle that is mapped: the edge circle, map_inner_pixels inside (setup, default 2).

        Cells on the found edge are only partly in the aperture, so they are not scanned.
        """
        circle = self._sample_circle()
        if circle is None:
            return None
        cx, cy, radius = circle
        from difra.gui.main_window_ext.technical.distance_settings import map_inner_pixels

        inset = map_inner_pixels(getattr(self.owner, "config", None)) * self._map_pixel_mm(xs, ys)
        inner = radius - inset
        if inner <= 0:
            return None
        return cx, cy, float(inner)

    def _spiral_points(self, xs, ys):
        """Centre-outward spiral. Points outside the lime circle are left out."""
        xs = np.asarray(xs, dtype=float).reshape(-1)
        ys = np.asarray(ys, dtype=float).reshape(-1)
        nx = int(xs.size)
        ny = int(ys.size)
        if nx < 1 or ny < 1:
            return []
        cy = (ny - 1) // 2
        cx = (nx - 1) // 2
        order = []
        seen = set()

        def add(iy, ix):
            key = (iy, ix)
            if key in seen or not (0 <= iy < ny and 0 <= ix < nx):
                return
            seen.add(key)
            order.append((int(iy), int(ix), float(xs[ix]), float(ys[iy])))

        iy, ix = cy, cx
        add(iy, ix)
        dirs = ((0, 1), (1, 0), (0, -1), (-1, 0))
        di = 0
        leg = 1
        need = nx * ny
        while len(order) < need and leg <= max(nx, ny) + 2:
            for _ in range(2):
                diy, dix = dirs[di]
                for _ in range(leg):
                    iy += diy
                    ix += dix
                    add(iy, ix)
                    if len(order) >= need:
                        break
                di = (di + 1) % 4
                if len(order) >= need:
                    break
            leg += 1
        if len(order) < need:
            rest = []
            for jy in range(ny):
                for jx in range(nx):
                    if (jy, jx) not in seen:
                        rest.append((max(abs(jy - cy), abs(jx - cx)), jy, jx))
            rest.sort()
            for _dist, jy, jx in rest:
                order.append((int(jy), int(jx), float(xs[jx]), float(ys[jy])))
        circle = self._map_circle(xs, ys)
        if circle is None:
            return order
        ccx, ccy, radius = circle
        sides = self.sides or {}
        clipped = sides.get("clipped") or {}
        from difra.gui.main_window_ext.technical.distance_settings import map_inner_pixels

        inset = map_inner_pixels(getattr(self.owner, "config", None)) * self._map_pixel_mm(xs, ys)

        def inside(x, y):
            if (x - ccx) ** 2 + (y - ccy) ** 2 > radius * radius + 1e-12:
                return False
            # Straight stage-limit edges: stay inside the limit by the same inset as the circle.
            if clipped.get("bottom") and y < float(sides["bottom"]) + inset - 1e-12:
                return False
            if clipped.get("top") and y > float(sides["top"]) - inset + 1e-12:
                return False
            if clipped.get("left") and x < float(sides["left"]) + inset - 1e-12:
                return False
            if clipped.get("right") and x > float(sides["right"]) - inset + 1e-12:
                return False
            return True

        return [point for point in order if inside(point[2], point[3])]

    def _missing_points(self):
        if self.roi is None or self.scan_xs is None or self.scan_ys is None:
            return []
        return [
            point
            for point in self._spiral_points(self.scan_xs, self.scan_ys)
            if not np.isfinite(self.roi[point[0], point[1]])
        ]

    def _missing_scattering_points(self):
        if self.iq_primary is None or self.scan_xs is None or self.scan_ys is None:
            return []
        return [
            point
            for point in self._spiral_points(self.scan_xs, self.scan_ys)
            if not np.any(np.isfinite(self.iq_primary[point[0], point[1], :]))
        ]

    def _store_scattering_cell(self, iy, ix, primary, secondary):
        from difra.gui.main_window_ext.technical.point_extras import _iq

        distance = getattr(self, "scattering_distance_cm", None)
        for alias, frame, cube_attr, q_attr in (
            ("PRIMARY", primary, "iq_primary", "q_primary"),
            ("SECONDARY", secondary, "iq_secondary", "q_secondary"),
        ):
            cube = getattr(self, cube_attr, None)
            q_axis = getattr(self, q_attr, None)
            if cube is None or q_axis is None or frame is None:
                continue
            iq = _iq(self.owner, alias, frame, distance_cm=distance)
            if iq is None:
                continue
            q, intensity = iq
            q = np.asarray(q, dtype=float)
            intensity = np.asarray(intensity, dtype=np.float32)
            # Rebuild the cube if the live integrate's q axis differs (distance / PONI).
            rebuild = intensity.size != cube.shape[2] or q.size != q_axis.size
            if not rebuild and q.size == q_axis.size:
                rebuild = not np.allclose(q, q_axis, rtol=0, atol=1e-5)
            if rebuild:
                ny, nx = cube.shape[0], cube.shape[1]
                new_cube = np.full((ny, nx, intensity.size), np.nan, dtype=np.float32)
                n_copy = min(cube.shape[2], intensity.size)
                new_cube[:, :, :n_copy] = cube[:, :, :n_copy]
                setattr(self, cube_attr, new_cube)
                setattr(self, q_attr, q)
                cube = new_cube
            n = min(int(cube.shape[2]), int(intensity.size))
            cube[iy, ix, :n] = intensity[:n]
            if n < cube.shape[2]:
                cube[iy, ix, n:] = np.nan

    def _acquire_scattering_points(self, points, seconds):
        """Beamstop-out map: PRIMARY+SECONDARY I(q) into the live cubes."""
        from difra.gui.main_window_ext.technical.map_stage import _frame_split

        total = len(points)
        done = 0
        self._pending_progress = (0, max(total, 1))
        for iy, ix, x, y in points:
            if self._abort:
                raise RuntimeError("Map stopped")
            self._cursor = (float(x), float(y))
            self._map_dirty = True
            try:
                move_xy(self.owner, float(x), float(y))
            except Exception as exc:
                done += 1
                self._pending_progress = (done, total)
                self._set_status(
                    "Skipped X=%.3f Y=%.3f after move retries — %s" % (x, y, exc)
                )
                continue
            n_frames, frame_s = _frame_split(self.owner, seconds)
            long = float(seconds) > 10.0 or n_frames > 1
            if long:
                self._start_frame_clock("Scattering map", n_frames, frame_s)
            try:
                primary, secondary = grab_chips(
                    self.owner, frame_s, frames=n_frames,
                    on_progress=self._note_frame_clock if long else None,
                    stop=lambda: bool(self._abort),
                )
            finally:
                if long:
                    self._stop_frame_clock()
            frame = _combine_chips(primary, secondary)
            self.show_detector_frame(frame, "scattering  X=%.3f  Y=%.3f" % (x, y), exposure=seconds)
            self.roi[iy, ix], self.outside[iy, ix] = frame_sums(frame)
            self._store_scattering_cell(iy, ix, primary, secondary)
            if self.i0_manual:
                self._rebuild_transmission()
            else:
                self._follow_max_roi_i0()
            # Refresh the file chosen at Start map (and the live mirror).
            self._write_chosen_map_file(scattering=True)
            done += 1
            self._pending_progress = (done, total)
            self._map_dirty = True
            self._scattering_dirty = True
            save_note = ""
            if self.map_save_path:
                save_note = "  → %s" % Path(self.map_save_path).name
            self._set_status(
                "Scattering %d / %d  X=%.3f Y=%.3f%s"
                % (done, total, x, y, save_note)
            )

    def _acquire_points(self, points, seconds):
        total = len(points)
        done = 0
        self._pending_progress = (0, max(total, 1))
        for iy, ix, x, y in points:
            if self._abort:
                raise RuntimeError("Map stopped")
            self._cursor = (float(x), float(y))
            self._map_dirty = True
            try:
                move_xy(self.owner, float(x), float(y))
            except Exception as exc:
                done += 1
                self._pending_progress = (done, total)
                self._set_status(
                    "Skipped X=%.3f Y=%.3f after move retries — %s" % (x, y, exc)
                )
                continue
            long = float(seconds) > 10.0
            if long:
                from difra.gui.main_window_ext.technical.map_stage import _frame_split

                n_frames, frame_s = _frame_split(self.owner, seconds)
                self._start_frame_clock("Map", n_frames, frame_s)
            try:
                frame = grab_primary(
                    self.owner, seconds,
                    on_progress=self._note_frame_clock if long else None,
                    stop=lambda: bool(self._abort),
                )
            finally:
                if long:
                    self._stop_frame_clock()
            self.show_detector_frame(frame, "map  X=%.3f  Y=%.3f" % (x, y), exposure=seconds)
            self.roi[iy, ix], self.outside[iy, ix] = frame_sums(frame)
            if self.i0_manual:
                self._rebuild_transmission()
            else:
                self._follow_max_roi_i0()
            done += 1
            self._pending_progress = (done, total)
            self._map_dirty = True
            self._set_status(
                "Map %d / %d  X=%.3f Y=%.3f  sum=%.0f"
                % (done, total, x, y, self.roi[iy, ix])
            )

    def _park_beamstop(self):
        beamstop_move(BEAMSTOP_OUT_DEG)
        self._sync_beamstop_ui(False, BEAMSTOP_OUT_DEG)

    def _insert_beamstop_for_map(self, seconds):
        """Beamstop in for mapping. Frames from 1 s, resend every 15 s, give up after 3 min."""
        if self._abort:
            raise RuntimeError("Map stopped")
        verify_beamstop(
            self.owner,
            max(float(seconds), 0.01),
            self._set_status,
            on_frame=self.show_detector_frame,
            in_deg=getattr(self, "_beamstop_in_deg", None),
            on_state=self._sync_beamstop_ui,
            stop=lambda: self._abort,
        )

    def _map_worker(self, points, seconds, scattering=False):
        """Run a map. True when every cell was measured."""
        complete = False
        self._beamstop_blocked = None
        try:
            if scattering:
                # Keep the beamstop out for the whole scattering run.
                try:
                    self._park_beamstop()
                except Exception as exc:
                    self._set_status("Beamstop out failed: %s" % exc)
                self._acquire_scattering_points(points, seconds)
                missing_fn = self._missing_scattering_points
                acquire_fn = self._acquire_scattering_points
                label = "Scattering map"
            else:
                self._insert_beamstop_for_map(seconds)
                self._acquire_points(points, seconds)
                missing_fn = self._missing_points
                acquire_fn = self._acquire_points
                label = "Map"
            continues = 0
            while continues < MAP_AUTO_CONTINUES and not self._abort:
                missing = missing_fn()
                if not missing:
                    break
                continues += 1
                self._set_status(
                    "%s pass done, %d empty — auto continue %d/%d in 1.5 s"
                    % (label, len(missing), continues, MAP_AUTO_CONTINUES)
                )
                time.sleep(1.5)
                if self._abort:
                    break
                acquire_fn(missing, seconds)
            missing = [] if self._abort else missing_fn()
            if self.i0_manual:
                self._rebuild_transmission()
            else:
                self._follow_max_roi_i0()
            self._cursor = None
            self._map_dirty = True
            self._scattering_dirty = bool(scattering)
            written = self._write_chosen_map_file(scattering=scattering)
            save_note = ""
            if written:
                save_note = "  saved %s" % written
            elif self.map_save_path:
                save_note = "  (save failed: %s)" % self.map_save_path
            if self._abort:
                self._set_status("%s stopped%s" % (label, save_note))
            elif missing:
                self._set_status(
                    "%s finished with %d empty cells after %d auto-continues%s"
                    % (label, len(missing), continues, save_note)
                )
            else:
                complete = True
                self._set_status(
                    "%s done  %d points from the centre%s" % (label, len(points), save_note)
                )
        except BeamstopNotConfirmed as exc:
            self._map_dirty = True
            self._beamstop_blocked = exc
            self._set_status("Map failed: %s" % exc)
        except Exception as exc:
            self._map_dirty = True
            self._set_status("Map failed: %s" % exc)
        finally:
            try:
                self._park_beamstop()
            except Exception as exc:
                self._set_status("Beamstop park failed: %s" % exc)
            try:
                self._write_chosen_map_file(scattering=scattering)
            except Exception:
                pass
            self._busy = False
            self._scattering_dirty = True
        return complete

    def _set_map_kind(self, kind):
        self.map_kind = kind
        self.map_range.switch(kind)
        if kind == "trans":
            self._rebuild_transmission()
        self.redraw()

    def _shown_map(self):
        if self.map_kind == "trans":
            self._rebuild_transmission()
            return self.transmission
        return self.roi

    def _nearest_cell(self, x_mm, y_mm):
        if self.scan_xs is None or self.scan_ys is None:
            return None, None
        xs = np.asarray(self.scan_xs, dtype=float)
        ys = np.asarray(self.scan_ys, dtype=float)
        if xs.size == 0 or ys.size == 0:
            return None, None
        ix = int(np.argmin(np.abs(xs - float(x_mm))))
        iy = int(np.argmin(np.abs(ys - float(y_mm))))
        return iy, ix

    # ---- I0 from the Background position ----------------------------------------------

    def _using_bg_i0(self):
        box = getattr(self, "i0_from_bg", None)
        return bool(getattr(self, "i0_bg", None)) and box is not None and box.isChecked()

    def i0_for_exposure(self, seconds):
        """I0 as an ROI sum for an exposure of `seconds` (rate x time), or None.

        With 'I0 from BG' on: the Background rate. Otherwise the map's I0 cell, which is
        only valid for the map's own exposure.
        """
        if self._using_bg_i0():
            return float(self.i0_bg["rate"]) * float(seconds)
        value = self._background_value()
        map_seconds = float(self.map_seconds or 0.0)
        if value is None or map_seconds <= 0:
            return None
        return float(value) * float(seconds) / map_seconds

    def _i0_settings(self):
        config = getattr(self.owner, "config", None) or {}
        try:
            seconds = float(config.get("i0_seconds", 10.0))
        except (TypeError, ValueError):
            seconds = 10.0
        try:
            frame = float(config.get("frame_time_s", 0.1))
        except (TypeError, ValueError):
            frame = 0.1
        return (seconds if seconds > 0 else 10.0), (frame if frame > 0 else 0.1)

    def measure_bg_i0(self, label="Background"):
        """Blocking: beamstop in, i0_seconds of summed frames here, ROI counts/s becomes I0."""
        self.i0_bg = self.measure_i0_rate(label)
        self._rebuild_transmission()
        self._redraw_requested = True
        return self.i0_bg["rate"]

    def measure_i0_rate(self, label):
        """Blocking: beamstop in, i0_seconds of summed frames here; returns the ROI counts/s and
        details (the panel's own I0 is not changed). Used for the technical I0 rates."""
        seconds, frame = self._i0_settings()
        n_frames = max(1, int(round(seconds / frame)))
        self._set_status("I0: beamstop in, %d x %.3g s at the %s position…" % (n_frames, frame, label))
        self._insert_beamstop_for_map(max(float(self.exposure.value()), 0.01))
        long = n_frames * frame > 10.0
        if long:
            self._start_frame_clock("I0", n_frames, frame)
        try:
            primary, secondary = grab_chips(
                self.owner, frame, n_frames,
                on_progress=self._note_frame_clock if long else None,
                stop=lambda: bool(self._abort),
            )
        finally:
            if long:
                self._stop_frame_clock()
            self._park_beamstop()
        combined = _combine_chips(primary, secondary)
        roi_sum, _outside = frame_sums(combined)
        total_s = n_frames * frame
        if not roi_sum > 0:
            raise RuntimeError("I0 measurement has no counts in the ROI (beam off or ROI wrong?)")
        try:
            x, y = read_xy(self.owner)
        except Exception:
            x = y = float("nan")
        result = {
            "rate": float(roi_sum) / total_s,
            "roi_sum": float(roi_sum),
            "seconds": total_s,
            "frames": n_frames,
            "frame_s": frame,
            "x_mm": float(x),
            "y_mm": float(y),
            "label": str(label),
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            # The whole I0 frame, time-normalized (counts/s), saved with each sample's map.
            "rate_image": (np.asarray(combined, dtype=np.float64) / total_s).astype(np.float32),
        }
        self._set_status(
            "I0 = %.5g ROI counts/s (%.4g counts in %g s, beamstop in, %s at X %.2f Y %.2f)"
            % (result["rate"], roi_sum, total_s, label, x, y)
        )
        return result

    def collect_map_background(self, seconds=None):
        """Blocking: background at this map's I0 cell, beamstop out, counts per second.

        Same idea as the Sept_26 stage GUI. Stored with the cell's own T so BG correction
        can scale by T_point / T_cell. Returns the stored dict.
        """
        from difra.gui.main_window_ext.technical.map_background import map_background_seconds

        if self.roi is None or self.scan_xs is None or self.bg_iy is None or self.bg_ix is None:
            raise RuntimeError("run a map first: the background is collected at its I0 cell")
        config = getattr(self.owner, "config", None)
        seconds = float(seconds or map_background_seconds(config))
        _i0_s, frame = self._i0_settings()
        n_frames = max(1, int(round(seconds / frame)))
        x = float(self.scan_xs[self.bg_ix])
        y = float(self.scan_ys[self.bg_iy])
        self._rebuild_transmission(refresh=False)
        t_cell = None
        if self.transmission is not None:
            value = float(np.asarray(self.transmission)[self.bg_iy, self.bg_ix])
            if np.isfinite(value) and value > 0:
                t_cell = value / 100.0
        self._set_status(
            "Map background: beamstop out, to the I0 cell X %.3f Y %.3f, %d x %.3g s…" % (x, y, n_frames, frame)
        )
        self._park_beamstop()
        move_xy(self.owner, x, y)
        if self._abort:
            raise RuntimeError("stopped")
        long = n_frames * frame > 10.0
        if long:
            self._start_frame_clock("Background", n_frames, frame)
        try:
            primary, secondary = grab_chips(
                self.owner, frame, n_frames,
                on_progress=self._note_frame_clock if long else None,
                stop=lambda: bool(self._abort),
            )
        finally:
            if long:
                self._stop_frame_clock()
        total_s = n_frames * frame
        self.map_bg = {
            "rate": _combine_chips(primary, secondary) / total_s,
            "seconds": total_s,
            "frames": n_frames,
            "frame_s": frame,
            "x_mm": x,
            "y_mm": y,
            "t_fraction": t_cell,
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        self._set_status(
            "Map background stored: %g s at the I0 cell X %.3f Y %.3f (T there %s), counts/s"
            % (total_s, x, y, "%.1f %%" % (100 * t_cell) if t_cell else "unknown, taken as 100 %")
        )
        return self.map_bg

    def start_collect_map_background(self):
        if self._busy:
            self._set_status("Busy: wait for the map, Find sides or Scan Disk to finish")
            return
        self._busy = True
        self._abort = False

        def work():
            try:
                self.collect_map_background()
            except Exception as exc:
                self._set_status("Map background failed: %s" % exc)
            finally:
                self._busy = False

        threading.Thread(target=work, name="map-background", daemon=True).start()

    def start_measure_i0(self):
        if self._busy:
            self._set_status("Busy: wait for the map, Find sides or Scan Disk to finish")
            return
        self._busy = True

        def work():
            try:
                self.measure_bg_i0("current")
            except Exception as exc:
                self._set_status("I0 measurement failed: %s" % exc)
            finally:
                self._busy = False

        threading.Thread(target=work, name="measure-i0", daemon=True).start()

    def _i0_source_text(self):
        if self._using_bg_i0():
            i0 = self.i0_bg
            return "I0 = %.5g ROI/s from %s (%g s, beamstop in, %s)" % (
                i0["rate"], i0["label"], i0["seconds"], i0["time"][11:16]
            )
        return None

    def _background_value(self):
        """ROI sum of I0 for the map's exposure, or None.

        'I0 from BG' on and measured: Background rate x map exposure (so T = (ROI/t) / rate).
        Otherwise the ROI sum at the map's I0 cell.
        """
        if self._using_bg_i0() and float(self.map_seconds or 0.0) > 0:
            self.i0 = float(self.i0_bg["rate"]) * float(self.map_seconds)
            return self.i0
        if (
            self.roi is None
            or self.bg_iy is None
            or self.bg_ix is None
            or not (0 <= self.bg_iy < self.roi.shape[0])
            or not (0 <= self.bg_ix < self.roi.shape[1])
        ):
            self.i0 = None
            return None
        value = self.roi[self.bg_iy, self.bg_ix]
        if not np.isfinite(value) or value == 0:
            self.i0 = None
            return None
        self.i0 = float(value)
        return self.i0

    def _max_roi_index(self):
        """Centre of the brightest complete 3x3 block of ROI sums."""
        if self.roi is None:
            return None, None
        data = np.asarray(self.roi, dtype=float)
        ny, nx = data.shape
        if ny < 3 or nx < 3:
            valid = np.isfinite(data) & (data != 0)
            if not np.any(valid):
                return None, None
            flat = int(np.argmax(np.where(valid, data, -np.inf)))
            iy, ix = np.unravel_index(flat, data.shape)
            return int(iy), int(ix)
        best_sum = None
        best = None
        for iy in range(1, ny - 1):
            for ix in range(1, nx - 1):
                patch = data[iy - 1:iy + 2, ix - 1:ix + 2]
                if not np.isfinite(patch).all():
                    continue
                total = float(np.sum(patch))
                if best_sum is None or total > best_sum:
                    best_sum = total
                    best = (iy, ix)
        if best is None:
            return None, None
        return int(best[0]), int(best[1])

    def _follow_max_roi_i0(self):
        if self.i0_manual:
            return False
        iy, ix = self._max_roi_index()
        if iy is None:
            self._rebuild_transmission()
            return False
        self.bg_iy = iy
        self.bg_ix = ix
        self._rebuild_transmission()
        return True

    def _rebuild_transmission(self, refresh=True):
        """T % = 100 x ROI / ROI at the I0 cell (auto: brightest 3x3 centre, or picked by hand)."""
        del refresh
        if self.roi is None:
            self.transmission = None
            return
        i0 = self._background_value()
        if i0 is None:
            self.transmission = np.full(self.roi.shape, np.nan)
            return
        self.transmission = 100.0 * self.roi / float(i0)

    def _i0_text(self):
        source = self._i0_source_text()
        if source:
            return source
        if self.scan_xs is None or self.bg_iy is None or self.bg_ix is None:
            return "I0: max 3×3 ROI (auto). Set I0 or right-click picks a cell; click a cell to move there."
        x = float(self.scan_xs[self.bg_ix])
        y = float(self.scan_ys[self.bg_iy])
        i0 = self._background_value()
        mode = "set by hand" if self.i0_manual else "auto max 3×3"
        if i0 is None:
            return "I0: X=%.3f Y=%.3f (%s)" % (x, y, mode)
        return "I0: X=%.3f Y=%.3f ROI=%.4g (%s)" % (x, y, i0, mode)

    def _set_background(self, iy, ix):
        """Use this map cell as I0."""
        self.i0_manual = True
        self.bg_iy = int(iy)
        self.bg_ix = int(ix)
        self._rebuild_transmission()
        x = float(self.scan_xs[self.bg_ix])
        y = float(self.scan_ys[self.bg_iy])
        i0 = self._background_value()
        if i0 is None:
            self._set_status("I0 set at X=%.3f Y=%.3f (no ROI value there yet)." % (x, y))
        else:
            self._set_status("I0 set by hand = %.4g at X=%.3f Y=%.3f. T %% = 100 x ROI / I0." % (i0, x, y))
        self.redraw()

    def auto_i0(self, quiet=False):
        """Back to automatic I0: centre of the brightest 3x3 block."""
        self.i0_manual = False
        if self.roi is None or self.scan_xs is None:
            if not quiet:
                self._set_status("Auto I0 on; it is chosen when a map runs")
            return
        iy, ix = self._max_roi_index()
        if iy is None:
            if not quiet:
                self._set_status("Auto I0: no complete 3×3 block of ROI sums yet")
            return
        self.bg_iy = int(iy)
        self.bg_ix = int(ix)
        self._rebuild_transmission()
        i0 = self._background_value()
        if not quiet:
            self._set_status(
                "Auto I0 = %s at X=%.3f Y=%.3f (max 3×3 centre)."
                % ("%.4g" % i0 if i0 is not None else "—", float(self.scan_xs[ix]), float(self.scan_ys[iy]))
            )
        self.redraw()

    def _mark_i0_cell(self):
        if self._using_bg_i0():
            return  # I0 is the Background measurement, not a map cell
        if self.scan_xs is None or self.bg_iy is None or self.bg_ix is None:
            return
        xs = np.asarray(self.scan_xs, dtype=float)
        ys = np.asarray(self.scan_ys, dtype=float)
        if not (0 <= self.bg_ix < xs.size and 0 <= self.bg_iy < ys.size):
            return
        dx = abs(float(xs[1] - xs[0])) if xs.size > 1 else 0.1
        dy = abs(float(ys[1] - ys[0])) if ys.size > 1 else 0.1
        self.ax.add_patch(Rectangle(
            (float(xs[self.bg_ix]) - dx / 2.0, float(ys[self.bg_iy]) - dy / 2.0),
            dx,
            dy,
            fill=False,
            edgecolor="lime",
            linewidth=1.8,
            linestyle="--",
        ))

    def _on_map_click(self, event):
        """Left click: move the stage there. Set I0 ticked, or right click: use the cell as I0."""
        if event.inaxes is not self.ax or event.xdata is None or event.ydata is None:
            return
        iy, ix = self._nearest_cell(event.xdata, event.ydata)
        if iy is None:
            return
        picking = self.set_i0.isChecked()
        if event.button in (2, 3) or picking:
            self._set_background(iy, ix)
            if picking:
                self.set_i0.setChecked(False)
            return
        if event.button != 1:
            return
        if self._busy or self.roi is None:
            self._set_status("Wait for the map to finish, then click a square.")
            return
        if self.edit_points.isChecked():
            self._toggle_point(iy, ix)
            return
        x = float(self.scan_xs[ix])
        y = float(self.scan_ys[iy])
        self._cursor = (x, y)
        self._map_dirty = True
        self._set_status("Moving to map cell X=%.3f Y=%.3f" % (x, y))
        self._run_stage(
            lambda: move_xy(self.owner, x, y),
            "At map cell X=%.3f Y=%.3f" % (x, y),
        )

    def _drop_colorbar(self):
        # The colour bar has its own fixed axes: empty it (and hide it) instead of removing
        # it, so the map's box never changes size.
        cax = getattr(self, "_cax", None)
        if cax is not None:
            cax.clear()
            cax.set_visible(False)
        self._cbar = None
        self.ax.set_position(MAP_AXES_RECT)

    def redraw(self):
        self._drop_colorbar()
        self.ax.clear()
        data = self._shown_map()
        if data is None or self.scan_xs is None:
            self.ax.set_axis_off()
            self.ax.text(0.5, 0.5, "No map yet", ha="center", va="center", transform=self.ax.transAxes)
            if operator_mode():
                from difra.gui.main_window_ext.technical.operator_style import paint_plot

                paint_plot(self.figure, self.ax)
            self.canvas.draw_idle()
            return
        xs = np.asarray(self.scan_xs, dtype=float)
        ys = np.asarray(self.scan_ys, dtype=float)
        dx = abs(float(xs[1] - xs[0])) if xs.size > 1 else max(abs(float(self.step.value())), 0.1)
        dy = abs(float(ys[1] - ys[0])) if ys.size > 1 else dx
        extent = [
            float(xs[0]) - dx / 2.0,
            float(xs[-1]) + dx / 2.0,
            float(ys[0]) - dy / 2.0,
            float(ys[-1]) + dy / 2.0,
        ]
        lo, hi = self.map_range.limits(data)
        hot = map_cmap(self.map_cmap.currentText())
        hot.set_bad("black")
        self.ax.set_facecolor("black")
        image = self.ax.imshow(
            data,
            origin="lower",
            cmap=hot,
            vmin=lo,
            vmax=hi,
            extent=extent,
            aspect="equal",
            interpolation="nearest",
        )
        if self.map_kind == "trans":
            i0 = self._background_value()
            # Short titles; the I0 details are in the I0 badge and line.
            if i0 is None:
                title = "Transmission %  (no I0 yet)"
            elif self._using_bg_i0():
                title = "Transmission %  (I0: Background)"
            elif self.i0_manual:
                title = "Transmission %  (I0: set by hand)"
            else:
                title = "Transmission %  (I0: max 3×3)"
            scale_label = "T %"
        else:
            title = "Sum map (ROI)"
            scale_label = "sum"
        if self.map_label:
            title = "%s   %s" % (self.map_label, title)
        # Fixed boxes for the map and its colour bar: titles and values never move or resize them.
        self.ax.set_position(MAP_AXES_RECT)
        cax = getattr(self, "_cax", None)
        if cax is None or cax.figure is not self.figure:
            cax = self._cax = self.figure.add_axes(MAP_CBAR_RECT)
        cax.clear()
        # Each colorbar wraps the axes' current locator; clear() keeps it, so without this
        # the chain grows by one per redraw and drawing hits RecursionError after ~1000 maps cells.
        cax.set_axes_locator(None)
        cax.set_position(MAP_CBAR_RECT)
        cax.set_visible(True)
        self._cbar = self.figure.colorbar(image, cax=cax)
        self._cbar.set_label(scale_label)
        self.ax.set_xlim(extent[0], extent[1])
        self.ax.set_ylim(extent[2], extent[3])
        self.ax.set_xlabel("X (mm)")
        self.ax.set_ylabel("Y (mm)")
        self.ax.set_title(title)
        self._mark_i0_cell()
        self.i0_label.setText(self._i0_text())
        self.i0_label.setToolTip(self._i0_text())
        circle = self._sample_circle()
        if circle is not None:
            cx, cy, radius = circle
            self.ax.add_patch(Circle(
                (cx, cy),
                radius,
                fill=False,
                edgecolor="lime",
                linewidth=1.6,
            ))
        mapped = self._map_circle()
        if mapped is not None:
            # map_inner_pixels (setup, default 2) inside the sides. Cells outside this are not scanned.
            self.ax.add_patch(Circle(
                (mapped[0], mapped[1]),
                mapped[2],
                fill=False,
                edgecolor="lime",
                linewidth=1.6,
                linestyle="--",
            ))
        # Straight stage-limit edges (find_sides_use_stage_limit_edge).
        sides = self.sides or {}
        clipped = sides.get("clipped") or {}
        if clipped and self.scan_xs is not None and self.scan_ys is not None:
            xs = np.asarray(self.scan_xs, dtype=float)
            ys = np.asarray(self.scan_ys, dtype=float)
            x0, x1 = float(xs[0]), float(xs[-1])
            y0, y1 = float(ys[0]), float(ys[-1])
            if clipped.get("bottom"):
                self.ax.plot([x0, x1], [float(sides["bottom"])] * 2, color="lime", lw=1.6)
            if clipped.get("top"):
                self.ax.plot([x0, x1], [float(sides["top"])] * 2, color="lime", lw=1.6)
            if clipped.get("left"):
                self.ax.plot([float(sides["left"])] * 2, [y0, y1], color="lime", lw=1.6)
            if clipped.get("right"):
                self.ax.plot([float(sides["right"])] * 2, [y0, y1], color="lime", lw=1.6)
        if self._cursor is not None:
            self.ax.plot(self._cursor[0], self._cursor[1], "+", color="white", markersize=10)
        for number, point in enumerate(self.scan_points, start=1):
            self.ax.plot(point["x"], point["y"], "o", color="cyan", markersize=6)
            self.ax.annotate(
                str(number),
                (point["x"], point["y"]),
                xytext=(5, 4),
                textcoords="offset points",
                color="white",
                fontsize=9,
                fontweight="bold",
                bbox={"facecolor": "black", "alpha": 0.6, "edgecolor": "none", "pad": 1},
            )
        self.canvas.draw_idle()

    def clear_points(self):
        """GUI thread: drop the chosen points (map overlay, owner list and the points table)."""
        if not self.scan_points and not getattr(self.owner, "transmission_scan_points", None):
            return
        self.scan_points = []
        self.owner.transmission_scan_points = []
        self._write_zone_points([])
        self._map_dirty = True
        self.redraw()

    def start_find_sides(self, silent=False):
        if self._busy:
            return
        self._abort = False
        self._busy = True
        self._find_sides_silent = bool(silent)
        self.clear_points()
        if not silent:
            if self.sides_dialog is None:
                self.sides_dialog = SidesProgressDialog(self.stop_work, self)
            self.sides_dialog.restart()
            self.sides_dialog.show()
            self.sides_dialog.raise_()
        else:
            self._set_status("Find sides, then the map")
        threading.Thread(target=self._sides_worker, daemon=True).start()

    def _sides_say(self, kind, payload):
        self._sides_events.put((kind, payload))

    def _selected_beamstop_angle(self):
        window = self.detector_window
        if window is None:
            return None
        try:
            return int(window.beamstop_angle.value())
        except Exception:
            return None

    def _sync_beamstop_ui(self, inserted, angle):
        window = self.detector_window
        if window is not None:
            window.show_beamstop_state(inserted, angle)

    def _measure_here(self, note=""):
        """Find sides probe: ROI sum for find_sides_exposure_s (scan_config, default 0.1 s), not the map exposure."""
        seconds = sides_exposure_s()
        frame = grab_primary(self.owner, seconds)
        self.show_detector_frame(frame, note, exposure=seconds)
        roi, _outside = frame_sums(frame)
        return roi

    def transmission_fraction_at(self, x_mm, y_mm):
        """Map T at a stage position, as a fraction (0–1), or None."""
        self._rebuild_transmission(refresh=False)
        if self.transmission is None or self.scan_xs is None:
            return None
        iy, ix = self._nearest_cell(x_mm, y_mm)
        if iy is None:
            return None
        value = self.transmission[iy, ix]
        if not np.isfinite(value):
            return None
        return max(float(value) / 100.0, 0.0)

    def transmission_fraction_here(self):
        """Map T at the current stage position, as a fraction (0–1)."""
        self._rebuild_transmission(refresh=False)
        if self.transmission is None or self.scan_xs is None:
            return None
        try:
            x, y = read_xy(self.owner)
        except Exception:
            return None
        iy, ix = self._nearest_cell(x, y)
        if iy is None:
            return None
        if not (0 <= iy < self.transmission.shape[0] and 0 <= ix < self.transmission.shape[1]):
            return None
        value = self.transmission[iy, ix]
        if not np.isfinite(value):
            return None
        return max(float(value) / 100.0, 0.0)

    def _sides_worker(self):
        """Find the aperture edges. Returns the sides dict, or None on failure."""
        sides = None
        try:
            self._sides_say("phase", "Beamstop out (it is only in while mapping)")
            self._park_beamstop()
            thresh = float(self.thresh.value())
            # Always start from the start-up centre (setup stage_start_mm), not wherever the stage is.
            from difra.gui.main_window_ext.technical.distance_settings import stage_start

            start_x, start_y = stage_start(getattr(self.owner, "config", None))
            if self._use_stage_limit_edge():
                self._sides_say(
                    "phase",
                    "Stage-limit as edge: ON  (if an edge is not found before ±%.1f mm, that limit is used as a straight side)"
                    % STAGE_MAX_MM,
                )
            else:
                self._sides_say(
                    "phase",
                    "Stage-limit as edge: OFF  (hitting ±%.1f mm fails Find sides; turn on find_sides_use_stage_limit_edge in setup)"
                    % STAGE_MAX_MM,
                )
            self._sides_say("phase", "Moving to the start position  X %.3f  Y %.3f" % (start_x, start_y))
            move_xy(self.owner, start_x, start_y)
            x, y = read_xy(self.owner)
            self._sides_say(
                "phase",
                "Checking the start position  (coarse %.1f mm, then halving to < %.1f mm; edge when the %g s sum < %.0f)"
                % (SIDES_COARSE_MM, SIDES_RESOLUTION_MM, sides_exposure_s(), thresh),
            )
            total = self._measure_here()
            self._sides_say("step", "X %.3f  Y %.3f   sum %.0f  %s" % (x, y, total, self._on_off(total, thresh)))
            if total < thresh:
                self._sides_say(
                    "phase",
                    "No beam through here, searching 1 mm left, 1 mm right, then 2 mm, and so on",
                )
                found = self._seek_outward(x, y, thresh)
                if found is None:
                    raise RuntimeError("Aperture not found (sum never ≥ %.0f)" % thresh)
                x, y, total = found
                self._sides_say("phase", "Aperture found at X %.3f  Y %.3f" % (x, y))
            left, left_clip = self._find_edge("Left", x, y, -1.0, 0.0, thresh)
            right, right_clip = self._find_edge("Right", x, y, 1.0, 0.0, thresh)
            cx_probe = 0.5 * (left + right)
            bottom, bottom_clip = self._find_edge("Bottom", cx_probe, y, 0.0, -1.0, thresh)
            top, top_clip = self._find_edge("Top", cx_probe, y, 0.0, 1.0, thresh)
            clipped = {
                "left": left_clip,
                "right": right_clip,
                "bottom": bottom_clip,
                "top": top_clip,
            }
            cx, cy, _radius = self._sides_geometry(left, right, bottom, top, clipped)
            if getattr(self, "_guard_setup_centre", False):
                from difra.gui.main_window_ext.technical.distance_settings import (
                    CENTRE_MAX_OFFSET_MM,
                    centre_offset_mm,
                )

                dist, sx, sy = centre_offset_mm(getattr(self.owner, "config", None), cx, cy)
                if dist > CENTRE_MAX_OFFSET_MM:
                    raise RuntimeError(
                        "Found centre X %.2f Y %.2f is %.1f mm from the setup centre "
                        "X %.2f Y %.2f (limit %.0f mm). The stage was not moved there."
                        % (cx, cy, dist, sx, sy, CENTRE_MAX_OFFSET_MM)
                    )
            self._sides_say("phase", "Moving to the centre  X %.3f  Y %.3f" % (cx, cy))
            move_xy(self.owner, cx, cy)
            sides = {
                "left": left, "right": right, "bottom": bottom, "top": top,
                "cx": cx, "cy": cy,
                "clipped": {name: True for name, flag in clipped.items() if flag},
            }
            self._pending_sides = sides
            dx = right - left
            dy = top - bottom
            clip_note = ""
            if sides["clipped"]:
                clip_note = "  (straight stage-limit edge: %s)" % ", ".join(sorted(sides["clipped"]))
            self._set_status(
                "Sides L=%.1f R=%.1f B=%.1f T=%.1f  centre %.2f, %.2f  dX=%.1f dY=%.1f mm%s"
                % (left, right, bottom, top, cx, cy, dx, dy, clip_note)
            )
            self._sides_say(
                "done",
                "Δx = %.1f mm    Δy = %.1f mm\n"
                "Centre  X %.2f   Y %.2f mm\n"
                "Each edge is where the sum drops below %.0f, found to < %.1f mm and rounded to %.1f mm.%s"
                % (
                    dx, dy, cx, cy, thresh, SIDES_RESOLUTION_MM, SIDES_ROUND_MM,
                    ("\nStraight stage-limit edge(s): %s." % ", ".join(sorted(sides["clipped"])))
                    if sides["clipped"] else "",
                ),
            )
        except Exception as exc:
            self._sides_fail_reason = str(exc)
            self._set_status("Find sides failed: %s" % exc)
            self._sides_say("failed", short_message(exc))
            if self._operator_then_map:
                self._operator_sides_failed = True
            sides = None
        finally:
            self._busy = False
        return sides

    @staticmethod
    def _on_off(total, thresh):
        return "beam" if total >= thresh else "blocked (edge)"

    def _probe(self, x, y, thresh):
        if self._abort:
            raise RuntimeError("Find sides stopped")
        move_xy(self.owner, x, y)
        total = self._measure_here()
        self._sides_say("step", "X %.3f  Y %.3f   sum %.0f  %s" % (x, y, total, self._on_off(total, thresh)))
        return total

    def _seek_outward(self, x0, y0, thresh):
        """Blocked start: 1 mm left, 1 mm right, then 2 mm left, 2 mm right, and so on.

        Each try is measured from the start. Stops at the first point in the beam, or when
        both directions are past the stage limit.
        """
        for n in range(1, 41):
            offset = n * SIDES_COARSE_MM
            blocked_both = True
            for sign in (-1.0, 1.0):
                x = x0 + sign * offset
                if not (STAGE_MIN_MM <= x <= STAGE_MAX_MM):
                    continue
                blocked_both = False
                total = self._probe(x, y0, thresh)
                self._set_status("Seek sum=%.0f at %.3f, %.3f" % (total, x, y0))
                if total >= thresh:
                    return x, y0, total
            if blocked_both:
                return None
        return None

    def _sweep_edge(self, name, start, direction, axis, thresh):
        """One continuous move up to the sweep length, checking the detector all the way;
        stop the stage (profiled) as soon as the sum drops below the threshold.

        Returns (on, off) distances from start bracketing the edge (off None if the
        sweep ended still in the beam), or None if a sweep could not be run.
        """
        length = sides_sweep_mm()
        fraction = sides_sweep_speed_fraction()
        end = start + direction * length
        end[axis] = float(np.clip(end[axis], STAGE_MIN_MM, STAGE_MAX_MM))
        reach = float(np.dot(end - start, direction))
        if reach <= 0.05:
            return None
        self._sides_say(
            "phase",
            "%s edge: sweeping %.1f mm, stopping when the sum drops below %.0f" % (name, reach, thresh),
        )
        move_xy(self.owner, start[0], start[1])
        box = {}

        def mover():
            try:
                sweep_to(self.owner, end[0], end[1], "x" if axis == 0 else "y", fraction)
            except Exception as exc:
                box["error"] = exc

        thread = threading.Thread(target=mover, name="sides-sweep", daemon=True)
        started = time.time()
        thread.start()
        on = 0.0
        off = None
        last_d = 0.0
        while thread.is_alive():
            if self._abort:
                stop_stage(self.owner)
                thread.join(5.0)
                raise RuntimeError("Find sides stopped")
            total = self._measure_here()
            try:
                px, py = read_xy(self.owner)
            except Exception:
                continue
            d = float(np.dot(np.array([px, py]) - start, direction))
            self._sides_say(
                "step", "X %.3f  Y %.3f   sum %.0f  %s  (sweeping)" % (px, py, total, self._on_off(total, thresh))
            )
            if total < thresh:
                off = max(d, last_d + 0.05)
                stop_stage(self.owner)
                break
            on = max(on, d)
            last_d = d
        thread.join(10.0)
        if "error" in box and off is None:
            self._sides_say("phase", "%s edge: sweep not available (%s), stepping instead" % (name, box["error"]))
            return None
        elapsed = max(time.time() - started, 1e-3)
        if off is None:
            # Reached the end of the sweep: check there, then carry on stepping from it.
            px, py = read_xy(self.owner)
            d = float(np.dot(np.array([px, py]) - start, direction))
            total = self._probe(px, py, thresh)
            if total < thresh:
                off = d
            else:
                self._sides_say("phase", "%s edge: still in the beam after %.1f mm" % (name, d))
                return d, None
        self._sides_say(
            "phase",
            "%s edge is between %.3f and %.3f mm (sweep %.1f s, about %.2f mm/s): halving"
            % (name, (start + direction * on)[axis], (start + direction * off)[axis], elapsed, last_d / elapsed if last_d else 0.0),
        )
        return on, off

    def _use_stage_limit_edge(self):
        from difra.gui.main_window_ext.technical.distance_settings import find_sides_use_stage_limit_edge

        return find_sides_use_stage_limit_edge(getattr(self.owner, "config", None))

    def _stage_limit_edge(self, name, direction, axis):
        """Stage-limit coordinate for this outward search, or None if the option is off."""
        if not self._use_stage_limit_edge():
            return None
        limit = STAGE_MIN_MM if float(direction[axis]) < 0 else STAGE_MAX_MM
        self._sides_say(
            "phase",
            "%s edge not found before the stage limit: using %.1f mm as a straight map edge"
            % (name, limit),
        )
        self._sides_say("edge", (name, limit))
        return float(limit)

    # Do not command moves onto ±STAGE_*_MM: the hardware path rejects the exact bound
    # ("Stage … exceeds limits [-14.0, 14.0]") even though the interval looks closed.
    _STAGE_LIMIT_PROBE_MARGIN_MM = 0.05

    @staticmethod
    def _at_or_past_stage_limit(coord, direction_axis):
        """True when the next probe is at/past the stage limit (do not move there)."""
        coord = float(coord)
        margin = TransmissionMapWindow._STAGE_LIMIT_PROBE_MARGIN_MM
        if float(direction_axis) < 0:
            return coord <= STAGE_MIN_MM + margin
        return coord >= STAGE_MAX_MM - margin

    @staticmethod
    def _is_stage_limit_error(exc):
        text = str(exc)
        if "exceeds limits" in text:
            return True
        try:
            from difra.hardware.xystages import StageAxisLimitError

            if isinstance(exc, StageAxisLimitError):
                return True
        except Exception:
            pass
        return False

    def _probe_or_limit(self, name, direction, axis, point, thresh):
        """Probe a point, or return ('limit', edge) if the stage limit blocks the move."""
        if self._at_or_past_stage_limit(point[axis], direction[axis]):
            limit = self._stage_limit_edge(name, direction, axis)
            if limit is not None:
                return "limit", limit
            raise RuntimeError("%s edge not found before the stage limit" % name)
        try:
            total = self._probe(float(point[0]), float(point[1]), thresh)
        except Exception as exc:
            if self._use_stage_limit_edge() and self._is_stage_limit_error(exc):
                limit = self._stage_limit_edge(name, direction, axis)
                if limit is not None:
                    return "limit", limit
            raise
        return "sum", total

    def _find_edge(self, name, x, y, dx, dy, thresh):
        """Coarse 1 mm steps out until the beam is blocked, then halve back and forth.

        Returns (edge_mm, clipped): clipped True when the stage limit was used as a straight edge.
        """
        start = np.array([x, y], dtype=float)
        direction = np.array([dx, dy], dtype=float)
        axis = 0 if dx else 1
        on = 0.0
        off = None
        # Sweeping is off by default (scan_config find_sides_use_sweep): it was unreliable.
        swept = self._sweep_edge(name, start, direction, axis, thresh) if sides_use_sweep() else None
        if swept is not None:
            on, off = swept
        bracketed_by_sweep = off is not None
        if off is None:
            self._sides_say("phase", "%s edge: %.1f mm steps until the beam is blocked" % (name, SIDES_COARSE_MM))
        for _ in range(0 if off is not None else 40):
            distance = on + SIDES_COARSE_MM
            point = start + direction * distance
            kind, value = self._probe_or_limit(name, direction, axis, point, thresh)
            if kind == "limit":
                return float(value), True
            if value < thresh:
                off = distance
                break
            on = distance
        if off is None:
            # Still in the beam after the last in-range step: next would be the limit.
            limit = self._stage_limit_edge(name, direction, axis)
            if limit is not None:
                return limit, True
            raise RuntimeError("%s edge not found within %.0f mm" % (name, 40 * SIDES_COARSE_MM))
        if not bracketed_by_sweep:
            self._sides_say(
                "phase", "%s edge is between %.3f and %.3f mm: halving" % (name, (start + direction * on)[axis], (start + direction * off)[axis])
            )
        while off - on > SIDES_RESOLUTION_MM:
            middle = 0.5 * (on + off)
            point = start + direction * middle
            kind, value = self._probe_or_limit(name, direction, axis, point, thresh)
            if kind == "limit":
                # Limit during refine: take the last in-beam side as the straight edge.
                return float(value), True
            if value >= thresh:
                on = middle
            else:
                off = middle
        edge = (start + direction * (0.5 * (on + off)))[axis]
        edge = round(edge / SIDES_ROUND_MM) * SIDES_ROUND_MM
        self._sides_say("edge", (name, edge))
        return float(edge), False

    def find_scan_points(self):
        self._rebuild_transmission()
        if self.transmission is None or self.sides is None:
            self._set_status("Find sides and run a map first")
            return
        if self._background_value() is None:
            self._set_status("Find Scan Points needs T %: no I0 cell yet (Auto I0 or Set I0)")
            return
        circle = self._map_circle()
        if circle is None:
            self._set_status("Find sides first")
            return
        # One point per target (scan_config.json), each cell used once, kept
        # point_edge_margin_px map pixels inside the mapped area; among cells
        # near the target T %, the lowest |T - target| + std of its 3x3 kernel.
        override = getattr(self, "_scan_point_targets", None)
        targets = list(override) if override else point_targets()
        margin = point_edge_margin_px()
        spacing = point_min_distance_px()
        points = choose_points(
            self.scan_xs,
            self.scan_ys,
            self.transmission,
            circle,
            self._map_step(),
            targets,
            point_target_tolerance(),
            margin,
            spacing,
        )
        self.scan_points = points
        self.owner.transmission_scan_points = list(points)
        self._write_zone_points(points)
        fallback = sum(1 for p in points if p["how"].startswith("closest T"))
        self._set_status(
            "%d points (T %% %s, %g px inside, %g px apart, closest T + even 3x3 kernel): %s%s"
            % (
                len(points),
                ", ".join("%g" % t for t in targets),
                margin,
                spacing,
                ", ".join("%d: %.1f%%" % (i + 1, p["t"]) for i, p in enumerate(points)),
                "  (%d by closest T: none near the target)" % fallback if fallback else "",
            )
        )
        if len(points) < len(targets):
            self._set_status(
                "Only %d of %d points could be placed (%g px inside, %g px apart)"
                % (len(points), len(targets), margin, spacing)
            )
        self.redraw()

    find_circle_points = find_scan_points  # compatibility alias

    def edit_point_protocol(self):
        """Dialog for the point protocol (targets, tolerance, edge margin); saved for next time."""
        dialog = QDialog(self)
        dialog.setWindowTitle("Point protocol")
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel(
            "One measurement point per target T %, each map cell used once.\n"
            "Candidates are cells within the tolerance of the target; the one with the lowest\n"
            "|T - target| + std of its 3x3 kernel is picked (else the closest T)."
        ))

        def row(label, widget):
            line = QHBoxLayout()
            line.addWidget(QLabel(label))
            line.addWidget(widget, 1)
            layout.addLayout(line)
            return widget

        targets = row("Targets T % (comma separated)", QLineEdit(", ".join("%g" % t for t in point_targets())))
        tolerance = QDoubleSpinBox()
        tolerance.setRange(0.0, 100.0)
        tolerance.setDecimals(1)
        tolerance.setValue(point_target_tolerance())
        row("Tolerance ± T %", tolerance)
        margin = QDoubleSpinBox()
        margin.setRange(0.0, 20.0)
        margin.setDecimals(1)
        margin.setValue(point_edge_margin_px())
        row("Inside the mapped area by (map px)", margin)
        spacing = QDoubleSpinBox()
        spacing.setRange(0.0, 50.0)
        spacing.setDecimals(1)
        spacing.setSingleStep(1.0)
        spacing.setValue(point_min_distance_px())
        row("Minimum distance between points (map px)", spacing)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        while dialog.exec_() == QDialog.Accepted:
            try:
                values = [float(v) for v in targets.text().replace(";", ",").split(",") if v.strip()]
                path = save_point_settings(values, tolerance.value(), margin.value(), spacing.value())
            except ValueError as exc:
                QMessageBox.warning(self, "Point protocol", "Targets: %s" % exc)
                continue
            self._set_status(
                "Point protocol: %d point(s) at %s %%, ±%g %%, %g px inside, %g px apart (saved to %s)"
                % (len(values), ", ".join("%g" % v for v in values), tolerance.value(), margin.value(), spacing.value(), path)
            )
            if self.scan_points and self.transmission is not None:
                self.find_scan_points()  # redo the current map's points with the new protocol
            return

    def _map_step(self):
        """Grid step of the current map (mm)."""
        step = None
        for axis in (self.scan_xs, self.scan_ys):
            values = np.asarray(axis if axis is not None else [], dtype=float)
            if values.size > 1:
                spacing = float(np.min(np.abs(np.diff(values))))
                if spacing > 0:
                    step = spacing if step is None else min(step, spacing)
        if step is None:
            step = abs(float(self.step.value()))
        return step

    def _write_zone_points(self, points):
        table = getattr(self.owner, "measurementPointsTable", None)
        if table is None:
            return
        table.blockSignals(True)
        try:
            table.setRowCount(len(points))
            for row, point in enumerate(points):
                display_id = row + 1
                id_item = QTableWidgetItem(str(display_id))
                id_item.setData(Qt.UserRole, display_id)
                id_item.setData(Qt.UserRole + 1, "map-%d" % display_id)
                table.setItem(row, 0, id_item)
                table.setItem(row, 1, QTableWidgetItem("%.3f" % float(point["x"])))
                table.setItem(row, 2, QTableWidgetItem("%.3f" % float(point["y"])))
                transmission = point.get("t")
                table.setItem(
                    row,
                    3,
                    QTableWidgetItem(
                        "" if transmission is None else "%.1f" % float(transmission)
                    ),
                )
            if hasattr(self.owner, "next_point_id"):
                self.owner.next_point_id = len(points) + 1
        finally:
            table.blockSignals(False)
        empty = getattr(self.owner, "measurementPointsEmpty", None)
        if empty is not None:
            empty.setVisible(len(points) == 0)

    def connect_motor(self, on_status=None):
        settings = self._motor_settings()
        self.motor.port = settings["port"]
        self.motor.baud = settings["baud"]
        self.motor.current_ma = settings["current_ma"]
        self.motor.speed = settings["speed_deg_s"]
        self.motor.accel = settings["accel_deg_s2"]
        self.motor.axis = settings["axis"]
        self.motor.steps_per_mm = settings["steps_per_mm"]
        self.motor.microsteps = int(settings.get("microsteps") or MOTOR_MICROSTEPS)
        self.motor.invert_direction = settings["invert_direction"]
        self._home_speed = settings["home_speed_deg_s"]
        self.motor.connect(on_status=on_status)

    def close_motor(self):
        self.motor.close()

    def _rotation_running(self):
        return bool(getattr(self, "_rotation_homing", False) or getattr(self, "_sample_photos_running", False))

    def _track_rotation(self, degrees, direction):
        """Keep the absolute angle from home (0) once home has been found."""
        if self.rotation_deg is not None:
            self.rotation_deg = (self.rotation_deg + float(degrees) * int(direction)) % 360.0

    def jog_motor(self, direction):
        if self._rotation_running():
            self._set_status("Rotation is busy")
            return
        direction = int(direction)
        if self._rotation_positive_only() and direction < 0:
            self._set_status("Rotation − jog disabled (degree_motor.positive_only)")
            return
        degrees = float(self.motor_deg.value())
        try:
            moved = self._motor_move_degrees(degrees, direction)
        except Exception as exc:
            if self.rotation_deg is not None:
                self.rotation_deg = None  # angle unknown: home again
                exc = "%s\n\nThe rotation needs to be homed again." % exc
            QMessageBox.warning(self, "Rotation", str(exc))
            return
        self._track_rotation(degrees, direction)
        if self.rotation_deg is None:
            self._set_status("Rotation moved %.4f mm-equivalent" % moved)
        else:
            self._set_status("Rotation moved %+.1f deg, now %.1f deg from home" % (degrees * direction, self.rotation_deg))

    def step_place(self, direction):
        """Operator arrows: one disk place, either way. Live keeps jog_motor."""
        if self._rotation_running():
            self._set_status("Rotation is busy")
            return
        direction = 1 if int(direction) >= 0 else -1
        degrees = float(SAMPLE_STEP_DEG)
        try:
            self._motor_move_degrees(degrees, direction, allow_negative=True)
        except Exception as exc:
            if self.rotation_deg is not None:
                self.rotation_deg = None
                exc = "%s\n\nThe rotation needs to be homed again." % exc
            QMessageBox.warning(self, "Rotation", str(exc))
            return
        self._track_rotation(degrees, direction)
        if self.rotation_deg is None:
            self._set_status("Rotation moved one place (%+.3f deg)" % (degrees * direction))
        else:
            self._set_status(
                "Rotation moved one place (%+.3f deg), now %.1f deg from home"
                % (degrees * direction, self.rotation_deg)
            )

    def _home_rotation(self, ask_photos=True):
        if self._busy or self._rotation_running():
            self._set_status("Rotation is already running")
            return
        show = getattr(self.owner, "show_left_camera", None)
        if callable(show):
            show()
        self._abort = False
        self.rotation_deg = None
        self._rotation_homing = True
        threading.Thread(
            target=self._rotation_home_worker,
            args=(bool(ask_photos),),
            name="rotation-home",
            daemon=True,
        ).start()

    def _camera_frame(self):
        camera = getattr(self.owner, "live_camera", None)
        latest = getattr(camera, "latest_frame", None)
        if not callable(latest):
            return None
        return latest()

    def _wait_for_camera(self, timeout_s):
        deadline = time.time() + float(timeout_s)
        while time.time() < deadline:
            if self._abort:
                return False
            if self._camera_frame() is not None:
                return True
            time.sleep(0.1)
        return False

    def _move_wait_s(self, degrees, extra_s):
        """Time for a normal move at the motor's speed and acceleration, plus extra_s."""
        speed = max(float(getattr(self.motor, "speed", 10.0) or 10.0), 0.1)
        accel = max(float(getattr(self.motor, "accel", 100.0) or 100.0), 0.1)
        return abs(float(degrees)) / speed + speed / accel + 0.3 + float(extra_s)

    def _home_wait_s(self, degrees):
        """Time for a homing move at the homing speed, plus 2 s for the camera to settle."""
        speed = max(float(getattr(self, "_home_speed", 10.0) or 10.0), 0.1)
        accel = max(float(getattr(self.motor, "accel", 100.0) or 100.0), 0.1)
        return abs(float(degrees)) / speed + speed / accel + 2.0

    @staticmethod
    def _shortest(degrees):
        """The same turn the shortest way round: -180 .. +180 deg."""
        return (float(degrees) + 180.0) % 360.0 - 180.0

    def _rotation_plan(self, degrees):
        """(amount_deg > 0, direction ±1) to apply a relative turn.

        Default: shortest way round. With degree_motor.positive_only, only direction +1
        (same as the + button), taking the long way when the shortest path would be −.
        """
        delta = self._shortest(degrees)
        if abs(delta) < 0.05:
            return 0.0, -1
        if self._rotation_positive_only():
            amount = delta % 360.0
            if amount < 0.05 or amount > 359.95:
                return 0.0, 1
            return float(amount), 1
        return abs(delta), (1 if delta > 0 else -1)

    def _motor_move_degrees(self, degrees, direction, speed=None, allow_negative=False):
        """Send a jog/move; blocks − direction when degree_motor.positive_only is on."""
        direction = int(direction)
        if not allow_negative and self._rotation_positive_only() and direction < 0:
            raise RuntimeError(
                "Rotation − moves are disabled (degree_motor.positive_only is true)"
            )
        kwargs = {}
        if speed is not None:
            kwargs["speed"] = speed
        return self.motor.move_degrees(float(degrees), direction, **kwargs)

    def _turn_forward(self, degrees, extra_s):
        """Normal move (not homing): shortest way, or positive-only when configured. Blocking."""
        amount, direction = self._rotation_plan(degrees)
        if amount < 0.05:
            return 0.0
        self._turn_and_wait(amount, direction, wait_s=self._move_wait_s(amount, extra_s))
        self._track_rotation(amount, direction)
        return float(amount) * float(direction)

    def _turn_and_wait(self, degrees, direction, wait_s=2.0, speed=None):
        try:
            self._motor_move_degrees(float(degrees), int(direction), speed=speed)
        except Exception:
            # The angle is no longer known: the next Scan Disk homes again.
            self.rotation_deg = None
            raise
        end = time.time() + float(wait_s)
        while time.time() < end:
            if self._abort:
                self._quick_stop()
                self.rotation_deg = None
                raise RuntimeError("Stopped")
            time.sleep(min(0.1, max(0.0, end - time.time())))

    def _red_mask(self, frame):
        import cv2

        hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
        low = cv2.inRange(hsv, (0, 80, 80), (10, 255, 255))
        high = cv2.inRange(hsv, (170, 80, 80), (180, 255, 255))
        mask = cv2.bitwise_or(low, high)
        kernel = np.ones((5, 5), np.uint8)
        return cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel)

    def _red_fraction(self, frame):
        """Share of the image that is red, 0..1."""
        if frame is None:
            return 0.0
        mask = self._red_mask(frame)
        return float(np.count_nonzero(mask)) / float(mask.size)

    def _red_line_angle(self, frame):
        """Image angle of the red marker, degrees from horizontal, or None."""
        if frame is None:
            return None
        import cv2

        mask = self._red_mask(frame)
        contours, _hier = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        if not contours:
            return None
        contour = max(contours, key=cv2.contourArea)
        if cv2.contourArea(contour) < 400:
            return None
        _center, size, _box_angle = cv2.minAreaRect(contour)
        long_side = max(float(size[0]), float(size[1]))
        short_side = min(float(size[0]), float(size[1]))
        if long_side < 40 or short_side <= 0 or long_side / short_side < 2.5:
            return None
        blob = np.zeros_like(mask)
        cv2.drawContours(blob, [contour], -1, 255, thickness=cv2.FILLED)
        ys, xs = np.nonzero(cv2.bitwise_and(mask, blob))
        points = np.column_stack((xs, ys)).astype(np.float32)
        vx, vy, _x0, _y0 = cv2.fitLine(points, cv2.DIST_L2, 0, 0.01, 0.01).reshape(-1)
        angle = float(np.degrees(np.arctan2(float(vy), float(vx))))
        while angle > 90.0:
            angle -= 180.0
        while angle < -90.0:
            angle += 180.0
        return angle

    def _steady_red_angle(self, shots=5, gap_s=0.2):
        """Median red-line angle over a few frames, or None if most frames miss it."""
        angles = []
        for index in range(int(shots)):
            if index:
                time.sleep(float(gap_s))
            angle = self._red_line_angle(self._camera_frame())
            if angle is not None:
                angles.append(angle)
        if len(angles) * 2 <= int(shots):
            return None
        return float(np.median(angles))

    def _rotation_home_worker(self, ask_photos=True):
        """Find the red line and level it. True when home is set to 0 deg.

        Home (button or Scan Disk) first sends the XY stage to its start-up position."""
        try:
            self.stage_to_start_now("Rotation home")
            _search_step, threshold = self._home_settings()
            self._set_status(
                "Rotation home: camera on, sweeping %.0f deg and watching for the red line (level within %.1f deg)"
                % (HOME_SWEEP_DEG, threshold)
            )
            if not self._wait_for_camera(8.0):
                self._set_status("Rotation home stopped: camera has no frame")
                return
            angle = self._sweep_for_red()
            if angle is None:
                return
            # Move by the measured angle: +5 deg measured -> turn +5 deg. If that makes it
            # worse the mapping is the other way round (flip); repeated overshoot halves the gain.
            flip = 1
            gain = 1.0
            worse = 0
            lost = 0
            for _move in range(HOME_MAX_MOVES):
                if self._abort:
                    self._set_status("Rotation home stopped")
                    return
                if abs(angle) <= threshold:
                    self._set_status("Rotation home done  angle %.2f deg, this is now 0 deg" % angle)
                    self.rotation_deg = 0.0
                    self._pending_home_done = bool(ask_photos)
                    return True
                size = min(abs(angle) * gain, HOME_JUMP_MAX_DEG)
                if self._rotation_positive_only():
                    direction = 1
                else:
                    direction = (1 if angle > 0 else -1) * flip
                self._set_status("angle %+.2f deg, moving %+.2f deg" % (angle, size * direction))
                try:
                    self._turn_and_wait(size, direction, wait_s=self._home_wait_s(size), speed=self._home_speed)
                except Exception as exc:
                    self._set_status("Rotation home stopped: %s" % exc)
                    return
                before = angle
                angle = self._steady_red_angle()
                while angle is None:
                    # Turning this way lost the line: go back the other way and look again.
                    if lost >= HOME_LOST_TRIES:
                        self._set_status("Rotation home stopped: red line lost after %d tries" % HOME_LOST_TRIES)
                        return
                    lost += 1
                    back = 1 if self._rotation_positive_only() else -direction
                    self._set_status(
                        "red line lost, turning %+.0f deg back (%d/%d)" % (HOME_LOST_BACK_DEG * back, lost, HOME_LOST_TRIES)
                    )
                    try:
                        self._turn_and_wait(HOME_LOST_BACK_DEG, back, wait_s=self._home_wait_s(HOME_LOST_BACK_DEG), speed=self._home_speed)
                    except Exception as exc:
                        self._set_status("Rotation home stopped: %s" % exc)
                        return
                    angle = self._steady_red_angle()
                    flip = -flip  # that way lost the line: the mapping is the other way round
                    direction = back
                    before = None
                self._set_status("found red  angle %+.2f deg" % angle)
                if before is None or abs(angle) < abs(before) - HOME_NOISE_DEG:
                    worse = 0
                    continue  # closer to level: keep moving by the measured angle
                if (angle > 0) == (before > 0):
                    # Same side and no closer: the turn went the wrong way.
                    if self._rotation_positive_only():
                        # Cannot reverse: keep going + and rely on a full turn / gain.
                        self._set_status(
                            "angle %+.2f -> %+.2f deg: wrong way, continuing in + only"
                            % (before, angle)
                        )
                    else:
                        flip = -flip
                        self._set_status(
                            "angle %+.2f -> %+.2f deg: turned the wrong way, reversing" % (before, angle)
                        )
                else:
                    # Crossed level and landed as far out: the move was too big.
                    gain *= 0.5
                    self._set_status(
                        "angle %+.2f -> %+.2f deg: overshot, moving %.0f%% of the angle now"
                        % (before, angle, 100.0 * gain)
                    )
                worse += 1
                if worse >= HOME_MAX_WORSE:
                    self._set_status("Rotation home stopped: angle not settling (%+.2f deg)" % angle)
                    return
            self._set_status("Rotation home stopped: angle still %+.2f deg" % angle)
        finally:
            self._rotation_homing = False

    def _red_seen(self, frame):
        """Angle of the red line if at least 1% of the image is red and it is line-shaped."""
        fraction = self._red_fraction(frame)
        if fraction < HOME_RED_FRACTION:
            return None, fraction
        return self._red_line_angle(frame), fraction

    def _sweep_for_red(self):
        """Turn up to 360 deg in one move, check the camera every 0.1 s, M410 once red is seen.

        Returns a steady angle reading, or None (the reason is already logged).
        """
        angle, fraction = self._red_seen(self._camera_frame())
        sweep_dir = 1 if self._rotation_positive_only() else ROTATION_DIRECTION
        if angle is not None:
            self._set_status("red already in view  %.2f%% of image  angle %.2f deg" % (100.0 * fraction, angle))
        else:
            try:
                self._motor_move_degrees(HOME_SWEEP_DEG, sweep_dir, speed=self._home_speed)
            except Exception as exc:
                self._set_status("Rotation home stopped: %s" % exc)
                return None
            started = time.time()
            deadline = started + self._home_wait_s(HOME_SWEEP_DEG) + 3.0
            found = False
            while time.time() < deadline:
                if self._abort:
                    self._quick_stop()
                    self._set_status("Rotation home stopped")
                    return None
                time.sleep(HOME_SWEEP_CHECK_S)
                angle, fraction = self._red_seen(self._camera_frame())
                if angle is not None:
                    self._quick_stop()
                    found = True
                    self._set_status(
                        "red seen after %.1f s (%.2f%% of image, angle %.2f deg): M410 stop"
                        % (time.time() - started, 100.0 * fraction, angle)
                    )
                    break
            if not found:
                self._set_status("Rotation home stopped: red line not found in a full turn")
                return None
            time.sleep(0.5)
        steady = self._steady_red_angle()
        tries = 0
        while steady is None and tries < HOME_LOST_TRIES:
            # Stopped just past the marker: come back and look again.
            tries += 1
            back_dir = 1 if self._rotation_positive_only() else -sweep_dir
            self._set_status(
                "red line out of view after the stop, turning %+.0f deg (%d/%d)"
                % (HOME_LOST_BACK_DEG * back_dir, tries, HOME_LOST_TRIES)
            )
            try:
                self._turn_and_wait(
                    HOME_LOST_BACK_DEG, back_dir, wait_s=self._home_wait_s(HOME_LOST_BACK_DEG), speed=self._home_speed
                )
            except Exception as exc:
                self._set_status("Rotation home stopped: %s" % exc)
                return None
            steady = self._steady_red_angle()
        if steady is None:
            self._set_status("Rotation home stopped: red line lost after the sweep")
            return None
        self._set_status("found red  angle %.2f deg" % steady)
        return steady

    def _quick_stop(self):
        try:
            self.motor.quick_stop()
        except Exception as exc:
            self._set_status("M410 quick stop failed: %s" % exc)

    def _ask_sample_photos(self):
        """After a manual Home: ask which samples are loaded and photograph those,
        plus Background, Empty and AgBh. Same format as Scan Disk: 1-3 or 1, 4, 7-9."""
        from difra.gui.main_window_ext.technical.scan_disk import SAMPLE_FIRST, SAMPLE_LAST, parse_samples

        text = str(getattr(self, "_last_loaded_samples", "") or "")
        while True:
            text, ok = QInputDialog.getText(
                self,
                "Sample images",
                "Home found. Which samples are loaded on the disk (%d-%d)?\n"
                "e.g. 1-3 or 1, 4, 7-9. Background, Empty and AgBh are always photographed.\n"
                "Leave empty or 0 for no images." % (SAMPLE_FIRST, SAMPLE_LAST),
                text=text,
            )
            text = str(text or "").strip()
            if not ok or text in ("", "0"):
                samples = []
                break
            try:
                samples = parse_samples(text)
                break
            except ValueError as exc:
                QMessageBox.warning(self, "Sample images", "Samples: %s" % exc)
        self.sample_images = [None] * SAMPLE_COUNT
        self.sample_disk.selected = None
        self._sample_dirty = True
        if not samples:
            self._set_status("Sample images skipped")
            return
        self._last_loaded_samples = text
        if self._sample_photos_running:
            return
        # New photos after a manual Home: a newly loaded disk, so the last scanned disk's
        # saved images and maps no longer belong to it.
        self.disk_index_file = None
        self.redo_target = None
        self._abort = False
        self._sample_photos_running = True
        # 0 Background, 1 Empty, 2 AgBh; sample n is at disk position n + 2
        positions = [0, 1, 2] + [n + 2 for n in samples]
        threading.Thread(
            target=self._sample_photo_worker, args=(positions,), name="sample-photos", daemon=True
        ).start()

    def _sample_photo_worker(self, positions):
        try:
            samples = [index - 2 for index in positions if index > 2]
            self._set_status(
                "Sample images: Background, Empty, AgBh, samples %s" % ", ".join(str(n) for n in samples)
            )
            self._photograph_positions(positions)
            if self._abort:
                self._set_status("Sample images stopped")
                return
            # Stay at the last photographed position: the next move is where the user sends it.
            self._set_status(
                "Sample images done (%d); staying at %.1f deg. Click a sample to send it to the detector."
                % (len(positions), self.rotation_deg or 0.0)
            )
        except Exception as exc:
            self._set_status("Sample images stopped: %s" % exc)
        finally:
            self._sample_photos_running = False

    def _image_title(self, index):
        """Disk position name, with the sample's QR name from Scan Disk when there is one."""
        title = sample_name(index)
        names = getattr(self._scan_disk, "sample_names", None) or {}
        slot = 1
        qr = names.get(index - slot) if index > slot else None
        return "%s  (%s)" % (title, qr) if qr and qr != title.replace(" ", "_") else title

    def gallery_images(self):
        """[(title, BGR frame)] for the Images view: this run's photos; positions without one
        come from the last Scan Disk's saved images (so they are there after a restart too)."""
        saved = self._saved_disk_images()
        items = []
        for index in range(len(self.sample_images)):
            frame = self.sample_images[index]
            if frame is None:
                frame = saved.get(index)
            if frame is not None:
                items.append((self._image_title(index), frame))
        return items

    def _saved_disk_images(self):
        """Position -> BGR image from the last disk: technical PNGs and each sample session's photo."""
        path = self.disk_index_file
        if path is None:
            return {}
        try:
            stamp = Path(str(path)).stat().st_mtime
        except OSError:
            return {}
        cache = getattr(self, "_disk_image_cache", None)
        if cache is not None and cache[0] == (str(path), stamp):
            return cache[1]
        import cv2
        import h5py
        from difra.gui.main_window_ext.technical.disk_index import find_session, load_index
        from difra.gui.main_window_ext.technical.scan_disk import DISK_OFFSET

        disk = load_index(path) or {}
        images = {}
        pairs = ((0, "BACKGROUND"), (1, "AGBH"), (EMPTY_INDEX, "EMPTY"))
        for position, kind in pairs:
            png = (disk.get("technical_images") or {}).get(kind)
            if png and Path(png).is_file():
                image = cv2.imread(str(png), cv2.IMREAD_COLOR)
                if image is not None:
                    images[position] = image
        config = getattr(self.owner, "config", None)
        for key, record in (disk.get("samples") or {}).items():
            try:
                position = int(record.get("position", int(key) + DISK_OFFSET))
                session = find_session(config, record)
                if session is None:
                    continue
                with h5py.File(str(session), "r") as handle:
                    data = handle.get("entry/images/img_001/data")
                    if data is None:
                        continue
                    rgb = np.asarray(data[()], dtype=np.uint8)
                if rgb.ndim == 3:
                    images[position] = np.ascontiguousarray(rgb[..., 2::-1])  # stored RGB -> BGR
            except Exception:
                logger.debug("No saved photo for disk sample %s", key, exc_info=True)
        self._disk_image_cache = ((str(path), stamp), images)
        return images

    def _photograph_positions(self, indices):
        """Turn (shortest way) to each disk position and keep a camera image. Blocking."""
        taken = 0
        for index in sorted(set(int(i) for i in indices)):
            if self._abort:
                raise RuntimeError("Stopped")
            if self.rotation_deg is None:
                raise RuntimeError("Rotation is not homed")
            self._turn_forward(index * SAMPLE_STEP_DEG - self.rotation_deg, SAMPLE_WAIT_S)
            frame = self._camera_frame()
            if frame is None:
                self._set_status("No camera image for %s" % sample_name(index))
                continue
            self.sample_images[index] = frame
            self._sample_dirty = True
            taken += 1
            self._set_status("Image  %s  at %.0f deg" % (sample_name(index), index * SAMPLE_STEP_DEG))
        return taken

    def _photograph_empty(self):
        """Operator only: camera image at the halfway angle, which is not a disk place."""
        if self._abort:
            raise RuntimeError("Stopped")
        if self.rotation_deg is None:
            raise RuntimeError("Rotation is not homed")
        angle = empty_angle_deg()
        self._turn_forward(angle - self.rotation_deg, SAMPLE_WAIT_S)
        frame = self._camera_frame()
        self.empty_image = frame
        if frame is None:
            self._set_status("No camera image for Empty")
            return 0
        self._set_status("Image  Empty  at %.1f deg" % angle)
        return 1

    def _turn_to_degrees(self, degrees_from_home, label):
        """Turn so this angle from home sits at the detector. Blocking."""
        if self.rotation_deg is None:
            raise RuntimeError("Rotation is not homed")
        target = (float(degrees_from_home) + self._detector_offset()) % 360.0
        self._turn_forward(target - self.rotation_deg, SAMPLE_WAIT_S)
        self._set_status("%s at the detector (%.1f deg from home)" % (label, self.rotation_deg))

    def _turn_to_detector(self, index):
        """Turn the shortest way so disk position `index` sits at the detector. Blocking."""
        if self.rotation_deg is None:
            raise RuntimeError("Rotation is not homed")
        target = (index * SAMPLE_STEP_DEG + self._detector_offset()) % 360.0
        self._turn_forward(target - self.rotation_deg, SAMPLE_WAIT_S)
        self._set_status("%s at the detector (%.1f deg from home)" % (sample_name(index), self.rotation_deg))

    def _show_sample_image(self, index):
        """Disk click: turn that position to the detector, and show its photo if there is one.

        After a Scan Disk, a measured sample's saved map is shown too (for investigation).
        """
        if index == EMPTY_INDEX:
            self._show_empty_place()
            return
        if self._sample_photos_running:
            self._set_status("Wait until the sample images are done; the camera is in use")
            return
        if self._redo is not None and self._redo.active():
            self._set_status("A redo is in progress: measure or cancel it before picking another sample")
            return
        frame = self.sample_images[index] if 0 <= index < len(self.sample_images) else None
        if frame is None:
            frame = self._saved_disk_images().get(index)
        show = getattr(self.owner, "show_sample_image", None)
        if frame is not None and callable(show):
            show(self._image_title(index), frame)
        if self._scan_disk_running:
            # Scan Disk owns the rotation: a disk click only shows the photo.
            self._set_status("%s: photo shown; the disk is not turned while Scan Disk runs" % sample_name(index))
            return
        moved = self._move_sample_to_detector(index)
        if self._scan_disk_running or self._busy:
            return
        self.redo_target = None
        try:
            session, label, n = self._saved_sample_at(index)
        except Exception:
            logger.warning("Could not look up the saved sample at position %d", index, exc_info=True)
            return
        if session is None:
            return
        if self.show_saved_map(session, label):
            self.redo_target = {
                "index_file": self.disk_index_file,
                "n": n,
                "position": index,
                "label": label,
                "session": session,
            }
            if not moved:
                self._set_status("%s: saved map shown, but the sample is NOT at the detector (rotation)" % label)

    def _show_empty_place(self):
        """Operator Empty, halfway between Background and AgBh. Not a numbered place."""
        if self._sample_photos_running:
            self._set_status("Wait until the sample images are done; the camera is in use")
            return
        frame = getattr(self, "empty_image", None)
        if frame is None:
            frame = self._saved_disk_images().get(EMPTY_INDEX)
        show = getattr(self.owner, "show_sample_image", None)
        if frame is not None and callable(show):
            show("Empty", frame)
        if self._scan_disk_running:
            self._set_status("Empty: photo shown; the disk is not turned while Scan Disk runs")
            return
        self._move_sample_to_detector(EMPTY_INDEX)

    def _move_sample_to_detector(self, index):
        """Turn so the sample photographed at index*12 deg sits at the detector. True when it is there."""
        if index == EMPTY_INDEX:
            name = "Empty"
            target = (empty_angle_deg() + self._detector_offset()) % 360.0
        else:
            name = sample_name(index)
            target = (index * SAMPLE_STEP_DEG + self._detector_offset()) % 360.0
        if self.rotation_deg is None:
            self._set_status("%s: rotation is not homed, press Home first to move it to the detector" % name)
            return False
        if self._rotation_running():
            self._set_status("Rotation is busy")
            return False
        # Every sample pick also sends the XY stage back to the start-up position.
        self._stage_to_start("%s picked" % name)
        amount, direction = self._rotation_plan(target - self.rotation_deg)
        if amount < 0.05:
            self._set_status("%s is at the detector (%.1f deg)" % (name, target))
            return True
        try:
            self._motor_move_degrees(amount, direction)
        except Exception as exc:
            self.rotation_deg = None  # angle unknown: press Home again
            QMessageBox.warning(self, "Rotation", "%s\n\nThe rotation needs to be homed again." % exc)
            return False
        self._track_rotation(amount, direction)
        self._set_status(
            "%s to detector: moved %+.1f deg, now %.1f deg from home"
            % (name, amount * direction, self.rotation_deg)
        )
        return True
