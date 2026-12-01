"""Live combined detector view, matching the stage GUI frame plot."""

import logging
import threading
import time

import numpy as np
from matplotlib import cm
from difra.gui.main_window_ext.technical.bad_pixel_mask import (
    apply_display_nans,
    combined_bad_mask,
)
from difra.gui.main_window_ext.technical.operator_mode import operator_mode
from difra.gui.main_window_ext.technical.map_stage import (
    BEAMSTOP_IN_DEG,
    BEAMSTOP_OUT_DEG,
    beamstop_in_deg,
    beamstop_move,
    frame_sums,
    grab_chips,
    grab_primary,
    set_active_roi,
)
from difra.gui.qt_compat import Qt, QTimer
from difra.gui.qt_compat import (
    QButtonGroup,
    QCheckBox,
    QDoubleSpinBox,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)
from matplotlib.backends.backend_qt5agg import FigureCanvasQTAgg
from matplotlib.figure import Figure
from matplotlib.patches import Rectangle

logger = logging.getLogger(__name__)


class DetectorViewWindow(QWidget):
    """PRIMARY, a gap (setup detector_gap_px), then SECONDARY. Hot scale, mean / max / sum."""

    def __init__(self, map_panel, parent=None):
        super().__init__(parent)
        self.map_panel = map_panel
        self.setWindowTitle("Detector — Operator" if operator_mode() else "Detector")
        if parent is None:
            self.resize(980, 460)
            self.setAttribute(Qt.WA_DeleteOnClose, False)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 2, 4, 2)
        layout.setSpacing(2)
        tools = QHBoxLayout()
        tools.setSpacing(4)
        self.beamstop_box = QCheckBox("Beamstop")
        self.beamstop_box.toggled.connect(self._on_beamstop_toggled)
        self.beamstop_label = QLabel("OUT %d°" % BEAMSTOP_OUT_DEG)
        tools.addWidget(self.beamstop_box)
        tools.addWidget(self.beamstop_label)
        self.beamstop_in_caption = QLabel("in°")
        tools.addWidget(self.beamstop_in_caption)
        self.beamstop_angle = QSpinBox()
        self.beamstop_angle.setRange(0, 180)
        owner = getattr(map_panel, "owner", None)
        config = getattr(owner, "config", None) if owner is not None else None
        self.beamstop_angle.setValue(beamstop_in_deg(config))
        self.beamstop_angle.setMaximumWidth(52)
        self.beamstop_angle.editingFinished.connect(self._on_beamstop_angle)
        tools.addWidget(self.beamstop_angle)
        self.clear_roi_btn = QPushButton("Clear")
        self.clear_roi_btn.clicked.connect(self.clear_roi)
        tools.addWidget(self.clear_roi_btn)
        self.roi_label = QLabel("full frame")
        tools.addWidget(self.roi_label)
        self._clim_min_caption = QLabel("min")
        tools.addWidget(self._clim_min_caption)
        self.frame_vmin = QLineEdit()
        self.frame_vmin.setPlaceholderText("auto")
        self.frame_vmin.setFixedWidth(72)
        tools.addWidget(self.frame_vmin)
        self._clim_max_caption = QLabel("max")
        tools.addWidget(self._clim_max_caption)
        self.frame_vmax = QLineEdit()
        self.frame_vmax.setPlaceholderText("auto")
        self.frame_vmax.setFixedWidth(72)
        tools.addWidget(self.frame_vmax)
        self.home_btn = QPushButton("Home")
        self.home_btn.setToolTip("Reset zoom and pan. Scroll to zoom, right-drag to pan.")
        self.home_btn.clicked.connect(self.home_detector)
        tools.addWidget(self.home_btn)
        tools.addStretch(1)
        self.frame_vmin.editingFinished.connect(self._on_contrast)
        self.frame_vmax.editingFinished.connect(self._on_contrast)

        correct = QHBoxLayout()
        correct.setSpacing(4)
        self.live_btn = QPushButton("Live")
        self.live_btn.setCheckable(True)
        self.live_btn.setChecked(True)
        self.live_btn.setToolTip("Show the detector output live. Turn off to keep a selected result.")
        self.live_btn.clicked.connect(self._on_live_toggled)
        correct.addWidget(self.live_btn)
        self._live_enabled = True
        self.bg_sub = QCheckBox("Bg sub")
        self.bg_sub.toggled.connect(self._on_bg_sub)
        correct.addWidget(self.bg_sub)
        self.trans_caption = QLabel("T %")
        correct.addWidget(self.trans_caption)
        self.trans_override = QLineEdit()
        self.trans_override.setPlaceholderText("auto")
        self.trans_override.setFixedWidth(48)
        self.trans_override.editingFinished.connect(self._on_trans_override)
        correct.addWidget(self.trans_override)
        self.view_raw = QPushButton("Raw")
        self.view_corr = QPushButton("Corrected")
        self._view_group = QButtonGroup(self)
        self._view_group.setExclusive(True)
        self.view_mode = "raw"
        for button, mode in ((self.view_raw, "raw"), (self.view_corr, "corr")):
            button.setCheckable(True)
            self._view_group.addButton(button)
            button.clicked.connect(lambda _checked=False, name=mode: self._set_view(name))
            correct.addWidget(button)
        self.view_raw.setChecked(True)
        self.combine_iq = QCheckBox("Combine I(q)")
        self.combine_iq.setChecked(True)
        self.combine_iq.setToolTip(
            "One I(q): mean of PRIMARY and SECONDARY where both cover q, each on its own elsewhere "
            "(2 cm: no SECONDARY below 5 and no PRIMARY above 20 nm^-1; 17 cm: all; setup iq_combine). Untick to see the two detectors separately."
        )
        self.combine_iq.toggled.connect(lambda _on: self._redraw_last())
        correct.addWidget(self.combine_iq)
        self.iq_log = QCheckBox("Log y")
        self.iq_log.setChecked(True)
        self.iq_log.setToolTip("I(q) y axis: log (ticked) or linear.")
        self.iq_log.toggled.connect(lambda _on: self._redraw_last())
        correct.addWidget(self.iq_log)
        self._iq_q_caption = QLabel("q")
        correct.addWidget(self._iq_q_caption)
        self.iq_qmin = QLineEdit("0.25")
        self.iq_qmin.setPlaceholderText("min")
        self.iq_qmin.setFixedWidth(64)
        self.iq_qmin.setToolTip("I(q) q range start (nm^-1). Blank = the data's smallest q.")
        correct.addWidget(self.iq_qmin)
        self._iq_q_dash = QLabel("–")
        correct.addWidget(self._iq_q_dash)
        self.iq_qmax = QLineEdit("")
        self.iq_qmax.setPlaceholderText("max")
        self.iq_qmax.setFixedWidth(64)
        self.iq_qmax.setToolTip("I(q) q range end (nm^-1). Blank = the largest q.")
        correct.addWidget(self.iq_qmax)
        self.iq_qmin.editingFinished.connect(self._redraw_last)
        self.iq_qmax.editingFinished.connect(self._redraw_last)
        self.cursor_label = QLabel("")
        correct.addWidget(self.cursor_label)
        self.note = QLabel("Initialize hardware to see the detector.")
        self.note.setWordWrap(False)
        correct.addWidget(self.note, 1)

        acquire = QHBoxLayout()
        acquire.setSpacing(4)
        self.frame_time_caption = QLabel("Frame time (s)")
        acquire.addWidget(self.frame_time_caption)
        # Fixed to the setup frame_time_s (default 0.1 s): long single frames saturate.
        self.acq_time = QDoubleSpinBox()
        self.acq_time.setDecimals(3)
        self.acq_time.setRange(0.001, 3600.0)
        self.acq_time.setValue(self._setup_frame_time())
        self.acq_time.setMaximumWidth(80)
        self.acq_time.setEnabled(False)
        self.acq_time.setToolTip("Every acquisition is summed frames of this length (setup frame_time_s).")
        acquire.addWidget(self.acq_time)
        self.frames_caption = QLabel("Frames")
        acquire.addWidget(self.frames_caption)
        self.acq_frames = QSpinBox()
        self.acq_frames.setRange(1, 100000)
        self.acq_frames.setValue(10)
        self.acq_frames.setMaximumWidth(70)
        acquire.addWidget(self.acq_frames)
        self.acq_total = QLabel("")
        acquire.addWidget(self.acq_total)
        self.acq_frames.valueChanged.connect(self._show_acq_total)
        self._show_acq_total()
        self.acquire_btn = QPushButton("Acquire")
        self.acquire_btn.setToolTip(
            "Take PRIMARY and SECONDARY: the sum of N frames of the frame time. Live is turned off. "
            "You are asked whether to record transmission for T % and Bg sub."
        )
        self.acquire_btn.clicked.connect(self.acquire)
        acquire.addWidget(self.acquire_btn)
        self.distance_check_btn = QPushButton("Distance check")
        self.distance_check_btn.setToolTip(
            "Treat the acquired image as AgBh and run Auto PONI using the "
            "2 cm / 17 cm toolbar toggle (no technical container required)."
        )
        self.distance_check_btn.clicked.connect(self.distance_check)
        acquire.addWidget(self.distance_check_btn)
        self.save_btn = QPushButton("Save…")
        self.save_btn.setToolTip("Save the shown image as combined, PRIMARY and SECONDARY TIFFs in a folder.")
        self.save_btn.clicked.connect(self.save_tiffs)
        acquire.addWidget(self.save_btn)
        self.use_map_t = QCheckBox("Use map T")
        self.use_map_t.setChecked(False)
        self.use_map_t.setToolTip(
            "When Bg sub needs T and you did not record it on Acquire: if the map has T at this "
            "stage position, use it. Record transmission on Acquire always measures with beamstop in."
        )
        acquire.addWidget(self.use_map_t)
        self.acq_status = QLabel("")
        acquire.addWidget(self.acq_status, 1)

        self.canvas_iq = None
        self.figure = Figure(figsize=(5.2, 4.2) if operator_mode() else (9.6, 3.6), dpi=100)
        self.canvas = FigureCanvasQTAgg(self.figure)
        self.canvas.setFocusPolicy(Qt.StrongFocus)
        if operator_mode():
            self.ax = self.figure.add_subplot(111)
            self.figure.subplots_adjust(left=0.02, right=0.98, bottom=0.02, top=0.92)
            self.figure_iq = Figure(figsize=(5.2, 4.2), dpi=100)
            self.canvas_iq = FigureCanvasQTAgg(self.figure_iq)
            self.ax_iq = self.figure_iq.add_subplot(111)
            self.figure_iq.subplots_adjust(left=0.14, right=0.97, bottom=0.16, top=0.90)
        else:
            grid = self.figure.add_gridspec(1, 2, width_ratios=[1.15, 1.0], wspace=0.35)
            self.ax = self.figure.add_subplot(grid[0, 0])
            self.ax_iq = self.figure.add_subplot(grid[0, 1])
            self.figure.subplots_adjust(left=0.03, right=0.98, bottom=0.18, top=0.88, wspace=0.35)
        self.ax.set_axis_off()
        self.ax.text(0.5, 0.5, "No frame yet", ha="center", va="center", transform=self.ax.transAxes)
        self.ax_iq.set_title("No PONI yet")
        if operator_mode() and self.canvas_iq is not None:
            from difra.gui.main_window_ext.technical.operator_style import paint_plot

            # Grey is for the I(q) plot. The detector image stays on the hot scale.
            paint_plot(self.figure_iq, self.ax_iq)
            self.figure.patch.set_facecolor("black")
            self.ax.set_facecolor("black")
        layout.addWidget(self.canvas, 1)
        # Frame statistics and T sit just under the image (not drawn over it).
        self.stats_label = QLabel("")
        self.stats_label.setStyleSheet("font-family: Consolas, monospace;")
        self.stats_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self.stats_label)
        # Controls sit under the detector image and I(q) plot.
        layout.addLayout(tools)
        layout.addLayout(correct)
        layout.addLayout(acquire)
        self._detector_layout = layout
        self._correct_row = correct
        self._acquire_row = acquire

        self._acquiring = False
        self._acq_started = 0.0
        self._acq_expected = 0.0
        self._acq_label = ""
        self._acq_result = None
        self._acq_phase = ""
        self._acq_clock = None
        self._frame_t = None  # (T fraction, where it came from) for the frame on screen
        self._save_dir = ""
        self._pending = None
        self._pending_error = None
        self._pending_beamstop = None
        self._pending_beamstop_ui = None
        self._live_stop = True
        self._live_thread = None
        self._last_image = None
        self._last_raw = None
        self._last_note = ""
        self._last_exposure = None
        self.roi = None
        self._selecting = False
        self._roi_press = None
        self._roi_last = None
        self._beamstop_busy = False
        self._beamstop_sync = False
        self._beamstop_in_angle = None  # angle it was put in at (None = out or unknown)
        self._frame_zoom = None
        self._pan_start = None
        self._clim_user = False
        self._clim_apply = False
        self._apply_operator_detector()
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._draw_pending)
        self._timer.start(50)
        self.canvas.mpl_connect("button_press_event", self._on_mouse_press)
        self.canvas.mpl_connect("motion_notify_event", self._on_mouse_motion)
        self.canvas.mpl_connect("button_release_event", self._on_mouse_release)
        self.canvas.mpl_connect("scroll_event", self._on_frame_scroll)

    def show_frame(self, image, note="", exposure=None, transmission=None):
        """transmission: (T fraction, source) measured for this frame; None = use the map / typed T."""
        redraw = image is self._last_raw or image is self._last_image
        self._clim_apply = bool(operator_mode() and not redraw and not self._clim_user)
        if transmission is not None or not redraw:
            # A redraw of the frame on screen (contrast, ROI, view) keeps its T; a new frame replaces it.
            self._frame_t = transmission
        raw = np.array(image, dtype=np.float64, copy=True)
        self._last_raw = raw
        self._last_note = str(note or "")
        self._last_exposure = None if exposure is None else float(exposure)
        self._pending = (raw, self._last_note, self._last_exposure)

    def show_capture_files(self, result_files, note="", exposure=None):
        """Show a technical or sample capture and refresh I(q) from those chips."""
        frames = {}
        for alias, path in (result_files or {}).items():
            key = str(alias).upper()
            if "PRIMARY" in key:
                name = "PRIMARY"
            elif "SECONDARY" in key:
                name = "SECONDARY"
            else:
                continue
            try:
                text = str(path)
                if text.lower().endswith(".npy"):
                    frames[name] = np.load(text)
                else:
                    frames[name] = np.loadtxt(text)
            except Exception:
                logger.debug("Could not load capture frame %s", path, exc_info=True)
        primary = frames.get("PRIMARY")
        secondary = frames.get("SECONDARY")
        if primary is None and secondary is None:
            return
        if primary is not None and secondary is not None:
            from difra.gui.main_window_ext.technical.map_stage import _combine_chips

            image = _combine_chips(primary, secondary)
        else:
            image = primary if primary is not None else secondary
        self.set_live(False)
        self.show_frame(image, note or "capture", exposure=exposure)

    def set_live(self, enabled):
        enabled = bool(enabled)
        self._live_enabled = enabled
        button = getattr(self, "live_btn", None)
        if button is not None and button.isChecked() != enabled:
            button.blockSignals(True)
            button.setChecked(enabled)
            button.blockSignals(False)

    def _on_live_toggled(self, checked):
        self._live_enabled = bool(checked)
        if checked:
            self.note.setText("Live detector.")

    def show_loaded_chips(self, chips, note="", exposure=None):
        """Show a PRIMARY and SECONDARY pair and leave Live off."""
        primary = (chips or {}).get("PRIMARY")
        secondary = (chips or {}).get("SECONDARY")
        if primary is None and secondary is None:
            self.set_live(False)
            self.note.setText("That measurement has no frames.")
            return
        if primary is not None and secondary is not None:
            from difra.gui.main_window_ext.technical.map_stage import _combine_chips

            image = _combine_chips(primary, secondary)
        else:
            image = primary if primary is not None else secondary
        self.set_live(False)
        self.show_frame(image, note or "result", exposure=exposure)

    def _poni_text(self, alias):
        owner = getattr(self.map_panel, "owner", None)
        if owner is None:
            return ""
        ponis = getattr(owner, "ponis", None) or {}
        for key, text in ponis.items():
            if alias in str(key).upper() and text:
                return str(text)
        collect = getattr(owner, "_collect_container_poni_text_by_alias", None)
        raw = str(getattr(owner, "_active_technical_container_path", "") or "").strip()
        if callable(collect) and raw:
            try:
                from pathlib import Path

                mapping = collect(Path(raw)) or {}
            except Exception:
                mapping = {}
            for key, text in mapping.items():
                if alias in str(key).upper() and text:
                    return str(text)
        return ""

    def _chip_mask(self, alias):
        from difra.gui.main_window_ext.technical.bad_pixel_mask import chip_bad_mask

        owner = getattr(self.map_panel, "owner", None)
        return chip_bad_mask(alias, getattr(owner, "config", None))

    def _update_iq(self, image):
        from difra.gui.main_window_ext.technical.agbh_20mm_poni import (
            _ai_from_poni,
            _integrate_iq,
            draw_iq_axes,
        )
        from difra.gui.main_window_ext.technical.bad_pixel_mask import (
            CHIP_PX,
            combine_gap_px,
        )

        self.ax_iq.clear()
        if operator_mode():
            from difra.gui.main_window_ext.technical.operator_style import paint_plot

            paint_plot(self.ax_iq.figure, self.ax_iq)
        primary_poni = self._poni_text("PRIMARY")
        if not primary_poni:
            self.ax_iq.set_title("No PONI yet")
            return
        array = np.asarray(image, dtype=float)
        if array.ndim != 2 or array.shape[1] < CHIP_PX:
            self.ax_iq.set_title("No PONI yet")
            return
        primary = np.where(np.isfinite(array[:, :CHIP_PX]), array[:, :CHIP_PX], 0.0)
        secondary = None
        if array.shape[1] >= CHIP_PX * 2:
            gap = combine_gap_px() if array.shape[1] >= CHIP_PX * 2 + combine_gap_px() else 0
            start = CHIP_PX + gap
            chip = array[:, start : start + CHIP_PX]
            if chip.shape[1] == CHIP_PX:
                secondary = np.where(np.isfinite(chip), chip, 0.0)
        try:
            q, intensity, iq_error = _integrate_iq(
                _ai_from_poni(primary_poni), primary, mask=self._chip_mask("PRIMARY")
            )
        except Exception as exc:
            q = np.array([])
            intensity = np.array([])
            iq_error = str(exc)
        q_s = None
        intensity_s = None
        iq_error_s = ""
        secondary_poni = self._poni_text("SECONDARY")
        if secondary is not None and secondary_poni:
            try:
                q_s, intensity_s, iq_error_s = _integrate_iq(
                    _ai_from_poni(secondary_poni),
                    secondary,
                    mask=self._chip_mask("SECONDARY"),
                )
            except Exception as exc:
                iq_error_s = str(exc)
        draw_iq_axes(
            self.ax_iq,
            q,
            intensity,
            q_s,
            intensity_s,
            iq_error,
            iq_error_s,
            primary_poni,
            combine=self.combine_iq.isChecked(),
            config=getattr(getattr(self.map_panel, "owner", None), "config", None),
            distance_cm=getattr(getattr(self.map_panel, "owner", None), "working_distance_cm", None),
            log_y=self.iq_log.isChecked(),
            q_min=self._q_box(self.iq_qmin),
            q_max=self._q_box(self.iq_qmax),
        )
        if operator_mode():
            from difra.gui.main_window_ext.technical.operator_style import paint_plot

            paint_plot(self.ax_iq.figure, self.ax_iq)

    def _setup_frame_time(self):
        """Frame length for acquisitions: setup frame_time_s (default 0.1 s)."""
        config = getattr(getattr(self.map_panel, "owner", None), "config", None)
        try:
            value = float((config or {}).get("frame_time_s", 0.1))
        except (TypeError, ValueError):
            value = 0.1
        return value if value > 0 else 0.1

    def _show_acq_total(self, *_args):
        total = float(self.acq_time.value()) * int(self.acq_frames.value())
        self.acq_total.setText("= %.4g s" % total)

    @staticmethod
    def _q_box(entry):
        """A typed q (nm^-1), or None for blank / not a number."""
        try:
            return float(entry.text().strip())
        except (TypeError, ValueError):
            return None

    def _set_view(self, mode):
        # Raw counts and corrected counts/s need different limits: each view keeps its own.
        limits = self.__dict__.setdefault("_limits_by_view", {})
        limits[self.view_mode] = (self.frame_vmin.text(), self.frame_vmax.text())
        self.view_mode = mode
        low, high = limits.get(mode, ("", ""))
        self.frame_vmin.setText(low)
        self.frame_vmax.setText(high)
        self._redraw_last()

    def _redraw_last(self):
        if self._last_raw is None:
            return
        self.show_frame(self._last_raw, self._last_note, exposure=self._last_exposure)

    def _manual_transmission(self):
        text = self.trans_override.text().strip()
        if not text:
            return None
        try:
            return max(float(text) / 100.0, 0.0)
        except ValueError:
            return None

    def _effective_transmission(self):
        return self._transmission_info()[0]

    def _transmission_info(self, lookup_map=True):
        """(T fraction or None, where it came from): typed > measured for this frame > map here.

        lookup_map=False skips the map lookup (it reads the stage position: not every live frame).
        """
        manual = self._manual_transmission()
        if manual is not None:
            return manual, "typed"
        if self._frame_t is not None and self._frame_t[0] is not None:
            return float(self._frame_t[0]), self._frame_t[1]
        if not lookup_map or not self.use_map_t.isChecked():
            return None, (self._frame_t[1] if self._frame_t else "")
        panel = self.map_panel
        lookup = getattr(panel, "transmission_fraction_here", None)
        if callable(lookup):
            try:
                looked = lookup()
            except Exception:
                looked = None
            if looked is not None and np.isfinite(looked):
                return float(looked), "map at this position"
        return None, (self._frame_t[1] if self._frame_t else "")

    def _corrected_image(self, raw, exposure):
        exposure = float(exposure) if exposure else 1.0
        if exposure <= 0:
            exposure = 1.0
        corr = np.asarray(raw, dtype=float) / exposure
        if not self.bg_sub.isChecked():
            return corr
        bg, t_bg = self._background_and_t()
        if bg is None or np.asarray(bg).shape != corr.shape:
            return corr
        use = self._effective_transmission()
        if use is None:
            use = 1.0
        # Clipped at 0: negative counts after subtraction are noise, not signal.
        return np.maximum(corr - np.asarray(bg, dtype=float) * (float(use) / t_bg), 0.0)

    def _background_and_t(self):
        """(background counts/s, T of the background spot): map BG (setup default) or technical."""
        from difra.gui.main_window_ext.technical.map_background import active_background

        owner = getattr(self.map_panel, "owner", None)
        image, t_bg, _label = active_background(owner)
        if image is None:
            return None, 1.0
        return np.asarray(image, dtype=float), (t_bg if t_bg and t_bg > 0 else 1.0)

    def _technical_background(self):
        """The background BG sub uses (map or technical, see map_background), or None."""
        return self._background_and_t()[0]

    def _on_bg_sub(self, checked):
        if checked and self._technical_background() is None:
            self.bg_sub.blockSignals(True)
            self.bg_sub.setChecked(False)
            self.bg_sub.blockSignals(False)
            self.note.setText("No background yet: 'Collect BG at I0' after a map, or a technical BACKGROUND.")
            QMessageBox.warning(
                self,
                "Background subtraction",
                "No background has been collected yet.\n\n"
                "After a map, press 'Collect BG at I0' (setup background_source 'map'), or collect a "
                "BACKGROUND in Technical Measurements. Then turn Bg sub on.",
            )
            return
        self._redraw_last()
        if checked:
            self.note.setText("Background subtraction: corr = meas/t − bg/t × T_point / T_bg-spot (map BG at its I0 cell, or technical).")
        else:
            self.note.setText("Background subtraction off. Corrected view is time-normalized only.")

    def _on_trans_override(self):
        self._redraw_last()
        use = self._effective_transmission()
        if self._manual_transmission() is not None and use is not None:
            self.note.setText("Using manual T = %.2f %%." % (100.0 * use))
        elif use is not None:
            self.note.setText("Using calculated T = %.2f %%." % (100.0 * use))
        else:
            self.note.setText("No T available (empty box uses map T).")

    def start_live(self):
        self._live_stop = False
        if self._live_thread is not None and self._live_thread.is_alive():
            return
        self._live_thread = threading.Thread(target=self._live_worker, name="detector-live", daemon=True)
        self._live_thread.start()

    def stop_live(self):
        self._live_stop = True

    def closeEvent(self, event):
        self.stop_live()
        if self.parent() is None:
            self.hide()
            event.ignore()
            return
        super().closeEvent(event)

    def _panel_busy(self):
        """Map, Find sides or a Scan Disk run owns the detectors."""
        return bool(getattr(self.map_panel, "_busy", False) or getattr(self.map_panel, "_scan_disk_running", False))

    def _live_worker(self):
        while not self._live_stop:
            if (
                not self._live_enabled
                or self._acquiring
                or not self.isVisible()
                or self._panel_busy()
            ):
                time.sleep(0.15)
                continue
            if not getattr(self.map_panel.owner, "hardware_initialized", False):
                self._pending_error = "Initialize hardware to see the detector."
                time.sleep(0.4)
                continue
            # Live view: one short frame (setup frame_time_s), not the map exposure, so it stays quick.
            seconds = self._setup_frame_time()
            try:
                frame = grab_primary(self.map_panel.owner, seconds)
            except Exception as exc:
                if self._live_stop:
                    break
                logger.info("Detector live frame failed: %s", exc)
                self._pending_error = "Live frame failed: %s" % exc
                time.sleep(1.0)
                continue
            if self._live_stop or self._panel_busy() or self._acquiring or not self._live_enabled:
                continue
            self.show_frame(frame, "live  %.3g s" % seconds, exposure=seconds)

    def show_beamstop_state(self, inserted, angle):
        """Record the servo position. Safe to call from the find-sides thread."""
        self._pending_beamstop_ui = (bool(inserted), int(angle))

    def _apply_beamstop_ui(self):
        pending = self._pending_beamstop_ui
        if pending is None:
            return
        self._pending_beamstop_ui = None
        inserted, angle = pending
        self._beamstop_in_angle = int(angle) if inserted else None
        self._set_beamstop_checked(inserted)
        if inserted:
            self.beamstop_label.setText("IN %d°" % angle)
        else:
            self.beamstop_label.setText("OUT %d°" % angle)

    # ---- Acquire / Save (like the stage GUI) ---------------------------------------

    def acquire(self):
        """N frames of the frame time on PRIMARY and SECONDARY, summed, held in memory."""
        if self._acquiring:
            return
        if self._panel_busy():
            self.acq_status.setText("Busy: wait for the map, Find sides or Scan Disk to finish.")
            return
        owner = getattr(self.map_panel, "owner", None)
        if not getattr(owner, "hardware_initialized", False):
            self.acq_status.setText("Initialize hardware first.")
            return
        # Operator: acquire detectors only — no T / background prompts.
        if operator_mode():
            record_t = False
        else:
            record_t = self._ask_record_transmission()
            if record_t is None:
                return
        seconds = float(self.acq_time.value())
        frames = int(self.acq_frames.value())
        self.set_live(False)
        self._acquiring = True
        self._acq_started = time.time()
        self._acq_expected = seconds * frames
        self._acq_label = "%d × %.3g s" % (frames, seconds)
        self._acq_result = None
        self._acq_want_bg_sub = bool(record_t)
        # Yes always measures with beamstop in — do not skip via typed T % or Use map T.
        measure_t = bool(record_t)
        self._acq_phase = "Measuring T at this point (beamstop in)…" if measure_t else ""
        self.acquire_btn.setEnabled(False)
        self.save_btn.setEnabled(False)
        self.acq_status.setText(self._acq_phase or "Acquiring %s…" % self._acq_label)
        threading.Thread(
            target=self._acquire_worker,
            args=(owner, seconds, frames, measure_t, None),
            name="detector-acquire",
            daemon=True,
        ).start()

    def distance_check(self):
        """Run Auto PONI on the acquired frame, treating it as AgBh."""
        if self._last_raw is None:
            QMessageBox.information(
                self,
                "Distance check",
                "Acquire an AgBh image first, then press Distance check.",
            )
            return
        if self._acquiring or self._panel_busy():
            self.acq_status.setText("Busy: wait for Acquire, map or Scan Disk to finish.")
            return
        owner = getattr(self.map_panel, "owner", None)
        if owner is None:
            QMessageBox.warning(self, "Distance check", "No main window owner for Auto PONI.")
            return
        primary, secondary = self._split_chips(np.asarray(self._last_raw, dtype=np.float64))
        if primary is None:
            QMessageBox.warning(self, "Distance check", "Could not split PRIMARY from the acquired image.")
            return
        from difra.gui.main_window_ext.technical.agbh_20mm_poni import build_agbh_poni_from_images
        from difra.gui.main_window_ext.technical.distance_settings import (
            default_working_distance_cm,
            nearest_distance,
        )

        cm = nearest_distance(
            getattr(owner, "working_distance_cm", None)
            if getattr(owner, "working_distance_cm", None) is not None
            else default_working_distance_cm(getattr(owner, "config", None))
        )
        self.acq_status.setText(
            "Distance check: fitting AgBh Auto PONI at %g cm (toolbar)…" % cm
        )
        accepted = build_agbh_poni_from_images(
            owner,
            primary,
            secondary,
            notify_if_skipped=True,
            require_approval=True,
            dialog_title="Distance check",
            distance_cm=cm,
            require_container=False,
            prefer_working_distance=True,
        )
        if accepted:
            self.acq_status.setText("Distance check: Auto PONI accepted.")
            self._redraw_last()
        else:
            self.acq_status.setText("Distance check: Auto PONI skipped or rejected.")

    def _ask_record_transmission(self):
        """Yes → record T for this acquire; No → acquire only; None → cancelled."""
        from difra.gui.main_window_ext.technical.map_background import active_background

        owner = getattr(self.map_panel, "owner", None)
        _bg, _t_bg, bg_label = active_background(owner)
        bg_note = (
            "\n\nBackground available: %s\nBg sub will use recorded T with that background."
            % bg_label
            if bg_label
            else "\n\nNo background loaded yet (technical BACKGROUND or Collect BG at I0). "
            "You can still record T; turn Bg sub on when a background is available."
        )
        reply = QMessageBox.question(
            self,
            "Record transmission?",
            "Record transmission for this acquire?\n\n"
            "Yes: measure T here (beamstop in), show Transmission %, and use it for "
            "Bg sub with the technical/map background.\n"
            "No: acquire the detectors only (no T measurement)."
            + bg_note,
            QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel,
            QMessageBox.Yes,
        )
        if reply == QMessageBox.Cancel:
            return None
        return reply == QMessageBox.Yes

    def _map_t_here(self):
        """(T fraction, note) from the transmission map at the stage position, or None.

        Only when the stage is inside a mapped cell (within half a map step of its centre)
        and that cell has a finite T; the map's own lookup snaps to the nearest cell even
        far outside the map.
        """
        from difra.gui.main_window_ext.technical.map_stage import read_xy

        panel = self.map_panel
        try:
            panel._rebuild_transmission(refresh=False)
            tmap = getattr(panel, "transmission", None)
            if tmap is None or panel.scan_xs is None or panel.scan_ys is None:
                return None
            x, y = read_xy(panel.owner)
            iy, ix = panel._nearest_cell(x, y)
            if iy is None:
                return None
            xs = np.asarray(panel.scan_xs, dtype=float)
            ys = np.asarray(panel.scan_ys, dtype=float)
            step = abs(float(np.min(np.abs(np.diff(xs))))) if xs.size > 1 else abs(float(panel.step.value()))
            if abs(xs[ix] - x) > 0.5 * step + 1e-6 or abs(ys[iy] - y) > 0.5 * step + 1e-6:
                return None
            value = float(np.asarray(tmap)[iy, ix])
            if not np.isfinite(value):
                return None
            return max(value / 100.0, 0.0), "map cell X %.2f Y %.2f" % (xs[ix], ys[iy])
        except Exception:
            logger.debug("Map T lookup failed", exc_info=True)
            return None

    def _i0_for_point_transmission(self, panel, seconds):
        """ROI-sum I0 for an exposure of `seconds`, or (None, reason).

        Order: I0 from BG / map cell (panel.i0_for_exposure), then technical BACKGROUND
        I0 from Scan Disk, then panel.i0_bg even if the 'I0 from BG' box is off.
        """
        lookup = getattr(panel, "i0_for_exposure", None)
        if callable(lookup):
            try:
                i0 = lookup(seconds)
            except Exception:
                logger.debug("i0_for_exposure failed", exc_info=True)
                i0 = None
            if i0 is not None and float(i0) > 0:
                source = "BG I0" if getattr(panel, "_using_bg_i0", lambda: False)() else "map I0"
                return float(i0), source
        tech = dict(getattr(panel, "technical_i0", None) or {})
        bg = tech.get("BACKGROUND") or getattr(panel, "i0_bg", None)
        if isinstance(bg, dict) and bg.get("rate"):
            try:
                rate = float(bg["rate"])
            except (TypeError, ValueError):
                rate = 0.0
            if rate > 0:
                return rate * float(seconds), "technical BACKGROUND I0"
        return None, "no I0 yet: measure I0 at the Background (Scan Disk / Measure I0 here), or run a map"

    def _measure_point_transmission(self, owner):
        """T at the stage's current position, like one map pixel.

        Beamstop in and checked (same check as the map), one frame at the map exposure,
        ROI sum ÷ I0 for that exposure (Background I0 rate x time, or the map's I0 cell),
        beamstop out again. Returns (T fraction or None, note).
        """
        panel = self.map_panel
        map_seconds = float(getattr(panel, "map_seconds", None) or 0.0)
        if map_seconds <= 0:
            try:
                map_seconds = float(panel.exposure.value())  # no map yet: the map panel's exposure
            except Exception:
                map_seconds = 0.1
        seconds = max(map_seconds, 0.01)
        i0, i0_source = self._i0_for_point_transmission(panel, seconds)
        if i0 is None:
            return None, i0_source
        panel._abort = False
        try:
            panel._beamstop_in_deg = int(self.beamstop_angle.value())
        except Exception:
            pass
        try:
            panel._insert_beamstop_for_map(seconds)
            frame = grab_primary(owner, seconds)
        finally:
            try:
                panel._park_beamstop()
            except Exception:
                logger.warning("Beamstop could not be parked after the T measurement", exc_info=True)
        roi_sum, _outside = frame_sums(frame)
        transmission = max(float(roi_sum) / float(i0), 0.0)
        return transmission, "measured at this point (ROI %.4g ÷ %s %.4g for %g s, beamstop in)" % (
            roi_sum, i0_source, i0, seconds)

    def _acquire_worker(self, owner, seconds, frames, measure_t=False, preset_t=None):
        t_info = preset_t
        try:
            if measure_t:
                value, note = self._measure_point_transmission(owner)
                t_info = (value, note)
                self._acq_started = time.time()  # countdown is for the acquire itself
                self._acq_phase = ""
            # Let a live grab already in progress finish first (it holds the capture lock).
            long = float(seconds) * int(frames) > 10.0
            if long:
                self._acq_clock = {
                    "done": 0, "total": int(frames), "per": float(seconds), "marked": time.time(),
                }

                def on_progress(done, total, per, remaining, _self=self):
                    del remaining
                    _self._acq_clock = {
                        "done": int(done), "total": int(total), "per": float(per), "marked": time.time(),
                    }
            else:
                on_progress = None
                self._acq_clock = None
            primary, secondary = grab_chips(owner, seconds, frames, on_progress=on_progress)
            self._acq_result = (True, primary, secondary, seconds * frames, time.time() - self._acq_started, t_info)
        except Exception as exc:
            logger.warning("Acquire failed", exc_info=True)
            self._acq_phase = ""
            self._acq_result = (False, None, None, None, str(exc), t_info)

    def _apply_acquire(self):
        if not self._acquiring:
            return
        result = self._acq_result
        if result is None and self._acq_phase:
            self.acq_status.setText(self._acq_phase)
            return
        if result is None:
            clock = self._acq_clock
            if isinstance(clock, dict) and clock.get("total"):
                from difra.gui.main_window_ext.technical.map_stage import frame_progress_text

                self.acq_status.setText(frame_progress_text(
                    "Acquiring", clock["done"], clock["total"], clock["per"], clock["marked"],
                ))
                return
            left = self._acq_expected - (time.time() - self._acq_started)
            if left > 0:
                self.acq_status.setText("Acquiring %s… %.0f s left" % (self._acq_label, left))
            else:
                self.acq_status.setText("Acquiring %s… reading out" % self._acq_label)
            return
        self._acq_result = None
        self._acq_clock = None
        self._acquiring = False
        self.acquire_btn.setEnabled(True)
        self.save_btn.setEnabled(True)
        ok, primary, secondary, exposure, extra, t_info = result
        if not ok:
            self.acq_status.setText("Acquire failed: %s" % extra)
            QMessageBox.warning(self, "Acquire", "Acquire failed:\n\n%s" % extra)
            return
        from difra.gui.main_window_ext.technical.map_stage import _combine_chips

        self.show_frame(
            _combine_chips(primary, secondary), "acquired %s" % self._acq_label, exposure=exposure,
            transmission=t_info,
        )
        t_text = ""
        if t_info is not None:
            t_text = "  T = %.1f %%" % (100.0 * t_info[0]) if t_info[0] is not None else "  T not measured: %s" % t_info[1]
            if t_info[0] is not None:
                # Keep the recorded T visible in the T % box for Bg sub / Corrected view.
                self.trans_override.blockSignals(True)
                self.trans_override.setText("%.2f" % (100.0 * float(t_info[0])))
                self.trans_override.blockSignals(False)
        if getattr(self, "_acq_want_bg_sub", False) and t_info is not None and t_info[0] is not None:
            if self._technical_background() is not None and not self.bg_sub.isChecked():
                self.bg_sub.blockSignals(True)
                self.bg_sub.setChecked(True)
                self.bg_sub.blockSignals(False)
                self._redraw_last()
                t_text += "  Bg sub on"
        self.acq_status.setText(
            "Acquired %s (%.4g s total) in %.1f s.%s Live is off." % (self._acq_label, exposure, extra, t_text)
        )

    def _split_chips(self, image):
        from difra.gui.main_window_ext.technical.bad_pixel_mask import split_combined

        return split_combined(image)

    def save_tiffs(self):
        """Save the shown image as <name>_combined / _PRIMARY / _SECONDARY .tiff in a folder."""
        if self._last_raw is None:
            QMessageBox.information(self, "Save", "Nothing to save yet: acquire an image first.")
            return
        raw = np.array(self._last_raw, dtype=np.float64, copy=True)
        corrected = self.view_mode == "corr"
        image = self._corrected_image(raw, self._last_exposure) if corrected else raw
        start = self._save_dir or self._default_save_dir()
        folder = QFileDialog.getExistingDirectory(self, "Save folder", start)
        if not folder:
            return
        self._save_dir = folder
        default = time.strftime("acq_%Y%m%d_%H%M%S")
        name, ok = QInputDialog.getText(self, "Save", "File name (no extension):", text=default)
        if not ok:
            return
        base = self._safe_tiff_name(name) or default
        if corrected:
            base += "_corrected"
        import os

        primary, secondary = self._split_chips(image)
        parts = [("combined", image), ("PRIMARY", primary)]
        if secondary is not None:
            parts.append(("SECONDARY", secondary))
        paths = [(os.path.join(folder, "%s_%s.tiff" % (base, part)), data) for part, data in parts]
        existing = [p for p, _data in paths if os.path.exists(p)]
        if existing:
            answer = QMessageBox.question(
                self,
                "Save",
                "These files already exist:\n\n%s\n\nOverwrite them?"
                % "\n".join(os.path.basename(p) for p in existing),
            )
            if answer != QMessageBox.Yes:
                return
        try:
            for path, data in paths:
                if corrected:
                    self._write_float_tiff(path, data)
                else:
                    self._write_raw_tiff(path, data)
        except Exception as exc:
            logger.warning("Save failed", exc_info=True)
            QMessageBox.warning(self, "Save", "Save failed:\n\n%s" % exc)
            return
        self.acq_status.setText("Saved %s_{%s}.tiff in %s" % (base, ",".join(p for p, _d in parts), folder))
        self._report("Saved %d TIFFs in %s" % (len(paths), folder))

    def _default_save_dir(self):
        from difra.gui.main_window_ext.technical.disk_index import data_root

        owner = getattr(self.map_panel, "owner", None)
        return str(data_root(getattr(owner, "config", None)))

    @staticmethod
    def _safe_tiff_name(name):
        safe = str(name).strip()
        for ch in ' <>:"/\\|?*':
            safe = safe.replace(ch, "_")
        while "__" in safe:
            safe = safe.replace("__", "_")
        return safe.strip("._")

    @staticmethod
    def _write_raw_tiff(path, image):
        import tifffile

        raw = np.asarray(image, dtype=float)
        raw = np.where(np.isfinite(raw), np.maximum(np.rint(raw), 0), 0)
        peak = float(raw.max()) if raw.size else 0.0
        raw = raw.astype(np.uint16 if peak <= np.iinfo(np.uint16).max else np.uint32)
        tifffile.imwrite(path, raw, photometric="minisblack")

    @staticmethod
    def _write_float_tiff(path, image):
        import tifffile

        tifffile.imwrite(path, np.asarray(image, dtype=np.float32), photometric="minisblack")

    def _draw_pending(self):
        self._apply_acquire()
        self._apply_beamstop_result()
        self._apply_beamstop_ui()
        error = self._pending_error
        if error and self._pending is None:
            self._pending_error = None
            self.note.setText(error)
            return
        pending = self._pending
        if pending is None:
            return
        self._pending = None
        self._pending_error = None
        image, note, exposure = pending
        self._last_image = image
        source = image
        if self.view_mode == "corr":
            source = self._corrected_image(image, exposure)
        shown = apply_display_nans(source, combined_bad_mask())
        if self._clim_apply:
            self._clim_apply = False
            self._write_operator_clim(shown)
        values = self._roi_values(shown)
        total = float(np.sum(values)) if values.size else 0.0
        mean = float(np.mean(values)) if values.size else 0.0
        maximum = float(np.max(values)) if values.size else 0.0
        vmin, vmax = self._frame_clim(shown)
        try:
            hot = cm.get_cmap("hot").copy()
        except Exception:
            hot = cm.hot
            if hasattr(hot, "copy"):
                hot = hot.copy()
        hot.set_bad("black")
        old_zoom = self._frame_zoom
        self.ax.clear()
        self.ax.set_facecolor("black")
        if operator_mode():
            self.figure.patch.set_facecolor("black")
        self.ax.imshow(shown, origin="upper", cmap=hot, vmin=vmin, vmax=vmax)
        self.ax.set_title("Corrected" if self.view_mode == "corr" else "Raw")
        self.ax.set_xticks([])
        self.ax.set_yticks([])
        height, width = shown.shape[:2]
        if old_zoom is not None:
            self.ax.set_xlim(*old_zoom[0])
            self.ax.set_ylim(*old_zoom[1])
        else:
            self.ax.set_xlim(-0.5, width - 0.5)
            self.ax.set_ylim(height - 0.5, -0.5)
        self.stats_label.setText(self._stats_text(mean, maximum, total))
        self._draw_roi_box()
        self._draw_roi_preview()
        if not str(note).startswith("live") or self._live_iq_due():
            try:
                self._update_iq(source)
            except Exception:
                logger.debug("I(q) update failed", exc_info=True)
                self.ax_iq.clear()
                self.ax_iq.set_title("No PONI yet")
                if operator_mode():
                    from difra.gui.main_window_ext.technical.operator_style import paint_plot

                    paint_plot(self.ax_iq.figure, self.ax_iq)
        self.canvas.draw_idle()
        if self.canvas_iq is not None:
            self.canvas_iq.draw_idle()
        roi_sum, _outside = frame_sums(image)
        suffix = ("  " + note) if note else ""
        self.note.setText("sum = %.4g%s" % (roi_sum, suffix))
        self._apply_beamstop_result()

    def _stats_text(self, mean, maximum, total):
        """mean / max / sum (over the ROI if one is set) and T with where it came from."""
        region = "ROI" if self.roi is not None else "full frame"
        value, source = self._transmission_info(lookup_map=self.bg_sub.isChecked())
        if value is not None:
            t_text = "T = %.1f %% (%s)" % (100.0 * value, source)
        elif source:
            t_text = "T: %s" % source
        elif operator_mode():
            t_text = "T: none"
        else:
            t_text = "T: none (tick Bg sub: Acquire then measures T here first)"
        return "%s   mean = %.4g   max = %.4g   sum = %.4g     %s" % (region, mean, maximum, total, t_text)

    def _roi_values(self, shown):
        if self.roi is None:
            return shown[np.isfinite(shown)]
        r0, r1, c0, c1 = self.roi
        region = shown[r0:r1, c0:c1]
        return region[np.isfinite(region)]

    def _roi_text(self):
        if self.roi is None:
            return "ROI: full frame"
        r0, r1, c0, c1 = self.roi
        return "ROI: %dx%d rows %d-%d cols %d-%d" % (
            r1 - r0, c1 - c0, r0, r1 - 1, c0, c1 - 1,
        )

    def _square_pixels(self, x0, y0, x1, y1, height, width):
        c0 = int(round(x0))
        r0 = int(round(y0))
        dc = int(round(x1)) - c0
        dr = int(round(y1)) - r0
        side = max(abs(dc), abs(dr), 1)
        c1 = c0 + (1 if dc >= 0 else -1) * side
        r1 = r0 + (1 if dr >= 0 else -1) * side
        r0, r1 = sorted((r0, r1))
        c0, c1 = sorted((c0, c1))
        r0 = max(0, min(height, r0))
        r1 = max(0, min(height, r1))
        c0 = max(0, min(width, c0))
        c1 = max(0, min(width, c1))
        if r1 <= r0:
            r1 = min(height, r0 + 1)
        if c1 <= c0:
            c1 = min(width, c0 + 1)
        return r0, r1, c0, c1

    def _parse_clim(self, entry):
        text = entry.text().strip()
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            return None

    def _frame_clim(self, image):
        finite = np.asarray(image, dtype=float)
        finite = finite[np.isfinite(finite)]
        vmin = self._parse_clim(self.frame_vmin)
        vmax = self._parse_clim(self.frame_vmax)
        if vmin is None:
            vmin = float(np.min(finite)) if finite.size else 0.0
        if vmax is None:
            vmax = float(np.max(finite)) if finite.size else 1.0
        if vmax <= vmin:
            vmax = vmin + 1.0
        return vmin, vmax

    def _on_contrast(self):
        if operator_mode():
            self._clim_user = True
            self._clim_apply = False
        if self._last_image is not None:
            self.show_frame(self._last_image, exposure=self._last_exposure)

    def _write_operator_clim(self, image):
        """Operator default: show the frame from the 1st to the 99th percentile."""
        finite = np.asarray(image, dtype=float)
        finite = finite[np.isfinite(finite)]
        if finite.size == 0:
            self.frame_vmin.setText("0")
            self.frame_vmax.setText("1")
            return
        low, high = np.percentile(finite, [1.0, 99.0])
        low = float(low)
        high = float(high)
        if high <= low:
            high = low + 1.0
        self.frame_vmin.setText("%g" % low)
        self.frame_vmax.setText("%g" % high)

    def _apply_operator_detector(self):
        """Hide the admin detector controls. Live never calls this."""
        if not operator_mode():
            return
        for widget in (
            self.beamstop_box,
            self.beamstop_label,
            self.beamstop_in_caption,
            self.beamstop_angle,
            self.clear_roi_btn,
            self.roi_label,
            self.bg_sub,
            self.trans_caption,
            self.trans_override,
            self.view_raw,
            self.view_corr,
            self.frame_time_caption,
            self.acq_time,
            self.frames_caption,
            self.acq_frames,
            self.acq_total,
            self.acquire_btn,
            self.distance_check_btn,
            self.acq_status,
            self.save_btn,
            self.use_map_t,
            self.cursor_label,
            self.note,
            self._clim_min_caption,
            self.frame_vmin,
            self._clim_max_caption,
            self.frame_vmax,
        ):
            widget.hide()
        # Room for operator stylesheet padding so "0.25" / clim values are not clipped.
        self.iq_qmin.setFixedWidth(72)
        self.iq_qmax.setFixedWidth(72)
        self.frame_vmin.setFixedWidth(80)
        self.frame_vmax.setFixedWidth(80)
        self.acq_frames.setMinimumWidth(78)
        self.acq_frames.setMaximumWidth(96)
        self._correct_row.addStretch(1)
        self._detector_layout.removeItem(self._acquire_row)
        from difra.gui.main_window_ext.technical.operator_style import (
            apply_operator_chrome,
            space_layouts,
        )
        apply_operator_chrome(self)
        space_layouts(self)
        self._place_operator_plot()

    def _place_operator_plot(self):
        """Image and I(q) each fill their own cell. Live keeps them on one canvas."""
        if self.canvas_iq is None:
            return
        panel = QWidget(self)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(4, 2, 4, 2)
        layout.setSpacing(6)
        layout.addWidget(self.canvas_iq, 1)
        row = QHBoxLayout()
        row.setSpacing(6)
        for widget in (
            self.combine_iq,
            self.iq_log,
            self._iq_q_caption,
            self.iq_qmin,
            self._iq_q_dash,
            self.iq_qmax,
        ):
            row.addWidget(widget)
        row.addStretch(1)
        layout.addLayout(row)
        self.iq_panel = panel
        under = QHBoxLayout()
        under.setSpacing(6)
        under.addWidget(self.live_btn)
        under.addWidget(self.home_btn)
        under.addStretch(1)
        self._detector_layout.addLayout(under)

    def _live_iq_due(self):
        """Live frames skip I(q) in the main window. Operator refreshes about once a second."""
        if not operator_mode():
            return False
        import time

        now = time.monotonic()
        if now - getattr(self, "_iq_live_at", 0.0) < 1.0:
            return False
        self._iq_live_at = now
        return True

    def refresh_iq(self):
        """Redraw I(q) from the frame on screen, using the PONIs just loaded."""
        image = getattr(self, "_last_raw", None)
        if image is None:
            image = getattr(self, "_last_image", None)
        if image is None:
            return
        try:
            self._update_iq(image)
        except Exception:
            logger.debug("I(q) refresh failed", exc_info=True)
        if self.canvas_iq is not None:
            self.canvas_iq.draw_idle()
        else:
            self.canvas.draw_idle()

    def home_detector(self):
        self._frame_zoom = None
        if self._last_image is not None:
            self.show_frame(self._last_image, exposure=self._last_exposure)

    def _on_mouse_press(self, event):
        if event.button in (2, 3):
            self._on_frame_pan_press(event)
            return
        self._on_roi_press(event)

    def _on_mouse_motion(self, event):
        self._on_cursor_move(event)
        if self._pan_start is not None:
            self._on_frame_pan_motion(event)
            return
        self._on_roi_motion(event)

    def _on_mouse_release(self, event):
        if self._pan_start is not None or event.button in (2, 3):
            self._on_frame_pan_release(event)
            return
        self._on_roi_release(event)

    def _on_cursor_move(self, event):
        if event.inaxes is not self.ax or event.xdata is None or self._last_image is None:
            self.cursor_label.setText("")
            return
        col = int(round(event.xdata))
        row = int(round(event.ydata))
        height, width = self._last_image.shape[:2]
        if not (0 <= row < height and 0 <= col < width):
            self.cursor_label.setText("")
            return
        val = self._last_image[row, col]
        if not np.isfinite(val):
            self.cursor_label.setText("col=%d  row=%d  masked" % (col, row))
        else:
            self.cursor_label.setText("col=%d  row=%d  = %.4g" % (col, row, float(val)))

    def _on_frame_scroll(self, event):
        if event.inaxes is not self.ax or event.xdata is None or event.ydata is None:
            return
        if event.button == "up" or getattr(event, "step", 0) > 0:
            scale = 0.8
        else:
            scale = 1.25
        x0, x1 = self.ax.get_xlim()
        y0, y1 = self.ax.get_ylim()
        x, y = event.xdata, event.ydata
        self.ax.set_xlim(x + (x0 - x) * scale, x + (x1 - x) * scale)
        self.ax.set_ylim(y + (y0 - y) * scale, y + (y1 - y) * scale)
        self._frame_zoom = (self.ax.get_xlim(), self.ax.get_ylim())
        self.canvas.draw_idle()

    def _on_frame_pan_press(self, event):
        if event.inaxes is not self.ax or event.xdata is None or event.ydata is None:
            return
        self._pan_start = (
            event.xdata, event.ydata, self.ax.get_xlim(), self.ax.get_ylim(),
        )

    def _on_frame_pan_motion(self, event):
        if self._pan_start is None or event.inaxes is not self.ax:
            return
        if event.xdata is None or event.ydata is None:
            return
        x0, y0, xlim, ylim = self._pan_start
        dx = event.xdata - x0
        dy = event.ydata - y0
        self.ax.set_xlim(xlim[0] - dx, xlim[1] - dx)
        self.ax.set_ylim(ylim[0] - dy, ylim[1] - dy)
        self._frame_zoom = (self.ax.get_xlim(), self.ax.get_ylim())
        self._pan_start = (
            event.xdata, event.ydata, self.ax.get_xlim(), self.ax.get_ylim(),
        )
        self.canvas.draw_idle()

    def _on_frame_pan_release(self, event):
        self._pan_start = None

    def start_roi_select(self):
        if self._last_image is None:
            self.note.setText("Wait for a frame, then drag a square on it.")
            return
        self._selecting = True
        self._roi_press = None
        self._roi_last = None
        self.note.setText("Drag a square on the detector image.")

    def apply_distance_roi(self, distance_cm):
        """ROI for the working distance (from the setup, 2 cm default), drawn on the image."""
        from difra.gui.main_window_ext.technical.distance_settings import roi_for_distance

        owner = getattr(self.map_panel, "owner", None)
        self._selecting = False
        self._roi_press = None
        self._roi_last = None
        self.roi = roi_for_distance(getattr(owner, "config", None), distance_cm)
        set_active_roi(self.roi)
        self.roi_label.setText(self._roi_text())
        self.note.setText("%g cm ROI: %s" % (float(distance_cm), self._roi_text()))
        if self._last_image is not None:
            self.show_frame(self._last_image, self._roi_text(), exposure=self._last_exposure)

    def clear_roi(self):
        self._selecting = False
        self._roi_press = None
        self._roi_last = None
        self.roi = None
        set_active_roi(None)
        self.roi_label.setText(self._roi_text())
        self.note.setText("ROI cleared. Summing the full frame.")
        if self._last_image is not None:
            self.show_frame(self._last_image, "ROI cleared", exposure=self._last_exposure)

    def _on_roi_press(self, event):
        if not self._selecting or event.inaxes is not self.ax or event.xdata is None:
            return
        self._roi_press = (event.xdata, event.ydata)
        self._roi_last = self._roi_press

    def _on_roi_motion(self, event):
        if not self._selecting or self._roi_press is None or event.inaxes is not self.ax:
            return
        if event.xdata is None:
            return
        self._roi_last = (event.xdata, event.ydata)
        if self._last_image is not None:
            self.show_frame(self._last_image, "dragging ROI", exposure=self._last_exposure)

    def _on_roi_release(self, event):
        if not self._selecting or self._roi_press is None or self._last_image is None:
            return
        end = self._roi_last or self._roi_press
        if event.inaxes is self.ax and event.xdata is not None:
            end = (event.xdata, event.ydata)
        height, width = self._last_image.shape[:2]
        self.roi = self._square_pixels(
            self._roi_press[0], self._roi_press[1], end[0], end[1], height, width,
        )
        set_active_roi(self.roi)
        self._selecting = False
        self._roi_press = None
        self._roi_last = None
        self.roi_label.setText(self._roi_text())
        self.note.setText("Map and Find sides will sum %s" % self._roi_text() + self._save_roi())
        self.show_frame(self._last_image, self._roi_text(), exposure=self._last_exposure)

    def _save_roi(self):
        """Keep the selected ROI in the setup (roi_by_distance_cm) for the current distance."""
        from difra.gui.main_window_ext.technical.distance_settings import (
            default_working_distance_cm,
            nearest_distance,
            save_roi_for_distance,
        )

        owner = getattr(self.map_panel, "owner", None)
        cm = nearest_distance(
            getattr(owner, "working_distance_cm", None)
            if getattr(owner, "working_distance_cm", None) is not None
            else default_working_distance_cm(getattr(owner, "config", None) if owner else None)
        )
        try:
            path = save_roi_for_distance(owner, cm, self.roi)
        except Exception as exc:
            logger.warning("Could not save the ROI to the setup", exc_info=True)
            return "  (not saved: %s)" % exc
        if path is None:
            return "  (not saved: no setup file)"
        logger.info("ROI for %g cm saved to %s: %s", float(cm), path, self.roi)
        return "  (saved for %g cm)" % float(cm)

    def _draw_roi_box(self):
        if self.roi is None:
            return
        r0, r1, c0, c1 = self.roi
        self.ax.add_patch(Rectangle(
            (c0 - 0.5, r0 - 0.5),
            c1 - c0,
            r1 - r0,
            fill=False,
            edgecolor="lime",
            linewidth=1.6,
        ))

    def _draw_roi_preview(self):
        if not self._selecting or self._roi_press is None or self._roi_last is None:
            return
        if self._last_image is None:
            return
        height, width = self._last_image.shape[:2]
        r0, r1, c0, c1 = self._square_pixels(
            self._roi_press[0], self._roi_press[1],
            self._roi_last[0], self._roi_last[1],
            height, width,
        )
        self.ax.add_patch(Rectangle(
            (c0 - 0.5, r0 - 0.5),
            c1 - c0,
            r1 - r0,
            fill=False,
            edgecolor="lime",
            linewidth=1.6,
            linestyle="--",
        ))

    def _on_beamstop_toggled(self, checked):
        if self._beamstop_sync:
            return
        if getattr(self.map_panel, "_busy", False):
            self._set_beamstop_checked(not checked)
            self.note.setText("Stop the map or Find sides before moving the beamstop.")
            return
        if self._beamstop_busy:
            self._set_beamstop_checked(not checked)
            return
        angle = int(self.beamstop_angle.value()) if checked else BEAMSTOP_OUT_DEG
        self._beamstop_busy = True
        self.beamstop_box.setEnabled(False)
        threading.Thread(
            target=self._beamstop_worker,
            args=(bool(checked), angle),
            daemon=True,
        ).start()

    def _on_beamstop_angle(self):
        if self._beamstop_sync or not self.beamstop_box.isChecked() or self._beamstop_busy:
            return
        angle = int(self.beamstop_angle.value())
        # editingFinished also fires when the box just loses focus (e.g. clicking the Beamstop
        # tick box): only move when the angle really changed, or that click is swallowed.
        if angle == self._beamstop_in_angle:
            return
        if getattr(self.map_panel, "_busy", False):
            self.note.setText("Stop the map or Find sides before moving the beamstop.")
            return
        self._beamstop_busy = True
        self.beamstop_box.setEnabled(False)
        threading.Thread(
            target=self._beamstop_worker,
            args=(True, angle),
            daemon=True,
        ).start()

    def _beamstop_worker(self, want_in, angle):
        try:
            moved = beamstop_move(angle)
            self._pending_beamstop = (True, want_in, moved, None)
        except Exception as exc:
            logger.info("Beamstop move failed: %s", exc)
            self._pending_beamstop = (False, want_in, angle, str(exc))
        finally:
            self._beamstop_busy = False

    def _apply_beamstop_result(self):
        pending = self._pending_beamstop
        if pending is None:
            return
        self._pending_beamstop = None
        ok, want_in, angle, error = pending
        self.beamstop_box.setEnabled(True)
        if not ok:
            self._beamstop_in_angle = None
            self._set_beamstop_checked(False)
            self.beamstop_label.setText("OUT %d°" % BEAMSTOP_OUT_DEG)
            self.note.setText("Beamstop move failed: %s" % error)
            self._report("Beamstop move failed: %s" % error)
            return
        self._beamstop_in_angle = int(angle) if want_in else None
        self._set_beamstop_checked(want_in)
        if want_in:
            self.beamstop_label.setText("IN %d°" % int(angle))
            self._report("Beamstop in (%d°)." % int(angle))
        else:
            self.beamstop_label.setText("OUT %d°" % int(angle))
            self._report("Beamstop out (%d°)." % int(angle))

    def _set_beamstop_checked(self, checked):
        self._beamstop_sync = True
        self.beamstop_box.setChecked(bool(checked))
        self._beamstop_sync = False

    def _report(self, text):
        report = getattr(self.map_panel, "_set_status", None)
        if callable(report):
            report(text)
