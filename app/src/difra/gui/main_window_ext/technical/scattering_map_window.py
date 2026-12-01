"""Live scattering map: scroll q-slices (or sum a q-range) of PRIMARY/SECONDARY I(q) cubes."""

from __future__ import annotations

import logging

import numpy as np
from matplotlib.backends.backend_qt5agg import FigureCanvasQTAgg
from matplotlib.figure import Figure
from matplotlib.patches import Rectangle

from difra.gui.qt_compat import (
    Qt,
    QButtonGroup,
    QComboBox,
    QDoubleSpinBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSlider,
    QVBoxLayout,
    QWidget,
)

logger = logging.getLogger(__name__)

MAP_AXES_RECT = [0.10, 0.10, 0.72, 0.80]
MAP_CBAR_RECT = [0.86, 0.10, 0.03, 0.80]


def _lookup_cmap(name):
    import matplotlib
    from matplotlib import cm

    registry = getattr(matplotlib, "colormaps", None)
    if registry is not None:
        return registry[name]
    return cm.get_cmap(name)


def _sum_q_image(cube, q, lo, hi):
    """Sum I over a q-range; keep unmeasured cells as NaN (nansum alone turns them into 0)."""
    if hi < lo:
        lo, hi = hi, lo
    q = np.asarray(q, dtype=float)
    mask = (q >= lo) & (q <= hi)
    if not np.any(mask):
        return np.full(cube.shape[:2], np.nan, dtype=float)
    sl = np.asarray(cube[:, :, mask], dtype=float)
    out = np.nansum(sl, axis=2)
    empty = ~np.any(np.isfinite(sl), axis=2)
    out = np.asarray(out, dtype=float)
    out[empty] = np.nan
    return out


def _map_limits(data, sum_mode=False):
    """Robust vmin/vmax. Sum mode uses tighter percentiles so maps are not washed out."""
    finite = data[np.isfinite(data)]
    if finite.size == 0:
        return 0.0, 1.0, False
    # Prefer positive values — empty/background zeros flatten contrast on hot.
    positive = finite[finite > 0]
    use = positive if positive.size >= max(3, finite.size // 50) else finite
    plo, phi = (5.0, 95.0) if sum_mode else (2.0, 98.0)
    lo = float(np.nanpercentile(use, plo))
    hi = float(np.nanpercentile(use, phi))
    if not np.isfinite(lo) or not np.isfinite(hi) or hi <= lo:
        lo = float(np.nanmin(use))
        hi = float(np.nanmax(use))
        if hi <= lo:
            hi = lo + 1.0
    use_log = bool(sum_mode and lo > 0 and hi / lo >= 20.0)
    if use_log:
        lo = max(lo, hi * 1e-6)
    return lo, hi, use_log


class ScatteringMapWindow(QWidget):
    """Shows one q-slice or a q-range sum from the live PRIMARY/SECONDARY cubes."""

    def __init__(self, panel, parent=None):
        super().__init__(parent)
        self.panel = panel
        self.setWindowTitle("Scattering map")
        self.setMinimumSize(720, 640)
        self._cbar = None
        self._cax = None
        self._selected = set()  # {(iy, ix), ...}

        root = QVBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)
        root.setSpacing(4)

        top = QHBoxLayout()
        top.setSpacing(4)
        self.stop_btn = QPushButton("Stop")
        self.stop_btn.setToolTip("Stop the map that is running on the transmission panel")
        self.stop_btn.clicked.connect(self.stop_map)
        top.addWidget(self.stop_btn)
        top.addSpacing(8)
        top.addWidget(QLabel("Detector"))
        self.det_primary = QPushButton("Primary")
        self.det_secondary = QPushButton("Secondary")
        self.det_group = QButtonGroup(self)
        self.det_group.setExclusive(True)
        for button, checked in ((self.det_primary, True), (self.det_secondary, False)):
            button.setCheckable(True)
            button.setChecked(checked)
            self.det_group.addButton(button)
            button.clicked.connect(self.refresh)
            top.addWidget(button)
        top.addSpacing(8)
        top.addWidget(QLabel("Show"))
        self.mode_slice = QPushButton("q slice")
        self.mode_sum = QPushButton("q sum")
        self.mode_group = QButtonGroup(self)
        self.mode_group.setExclusive(True)
        for button, checked in ((self.mode_slice, True), (self.mode_sum, False)):
            button.setCheckable(True)
            button.setChecked(checked)
            self.mode_group.addButton(button)
            button.clicked.connect(self._on_mode)
            top.addWidget(button)
        top.addSpacing(8)
        self.cmap = QComboBox()
        self.cmap.addItems(("hot", "turbo", "plasma", "viridis", "inferno", "magma", "RdBu_r", "coolwarm"))
        self.cmap.currentTextChanged.connect(lambda _n: self.refresh())
        top.addWidget(self.cmap)
        self.clear_sel_btn = QPushButton("Clear selection")
        self.clear_sel_btn.setToolTip("Clear the clicked map cells used for the mean I(q)")
        self.clear_sel_btn.clicked.connect(self.clear_selection)
        top.addWidget(self.clear_sel_btn)
        self.save_btn = QPushButton("Save to session")
        self.save_btn.setToolTip("Write the current cubes into the open sample session (if any)")
        self.save_btn.clicked.connect(self.save_to_session)
        top.addWidget(self.save_btn)
        top.addStretch(1)
        root.addLayout(top)

        slice_row = QHBoxLayout()
        slice_row.setSpacing(4)
        slice_row.addWidget(QLabel("q"))
        self.q_slider = QSlider(Qt.Horizontal)
        self.q_slider.setMinimum(0)
        self.q_slider.setMaximum(0)
        self.q_slider.valueChanged.connect(self._on_slider)
        slice_row.addWidget(self.q_slider, 1)
        self.q_label = QLabel("—")
        self.q_label.setMinimumWidth(90)
        slice_row.addWidget(self.q_label)
        root.addLayout(slice_row)

        sum_row = QHBoxLayout()
        sum_row.setSpacing(4)
        sum_row.addWidget(QLabel("q min"))
        self.qmin = QDoubleSpinBox()
        self.qmin.setDecimals(3)
        self.qmin.setRange(0.0, 100.0)
        self.qmin.setSingleStep(0.1)
        self.qmin.valueChanged.connect(self.refresh)
        sum_row.addWidget(self.qmin)
        sum_row.addWidget(QLabel("q max"))
        self.qmax = QDoubleSpinBox()
        self.qmax.setDecimals(3)
        self.qmax.setRange(0.0, 100.0)
        self.qmax.setSingleStep(0.1)
        self.qmax.valueChanged.connect(self.refresh)
        sum_row.addWidget(self.qmax)
        sum_row.addWidget(QLabel("nm^-1"))
        sum_row.addStretch(1)
        root.addLayout(sum_row)
        self._sum_widgets = (self.qmin, self.qmax)
        self._set_sum_enabled(False)

        self.figure = Figure(figsize=(6.2, 5.0), dpi=100)
        self.canvas = FigureCanvasQTAgg(self.figure)
        self.canvas.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.ax = self.figure.add_subplot(111)
        self.ax.set_position(MAP_AXES_RECT)
        self.canvas.mpl_connect("button_press_event", self._on_click)
        root.addWidget(self.canvas, 2)

        iq_row = QHBoxLayout()
        iq_row.setSpacing(4)
        iq_row.addWidget(QLabel("I(q)  xmin"))
        self.iq_xmin = QDoubleSpinBox()
        self.iq_xmin.setDecimals(3)
        self.iq_xmin.setRange(0.0, 100.0)
        self.iq_xmin.setSingleStep(0.05)
        self.iq_xmin.valueChanged.connect(self._draw_iq)
        iq_row.addWidget(self.iq_xmin)
        iq_row.addWidget(QLabel("xmax"))
        self.iq_xmax = QDoubleSpinBox()
        self.iq_xmax.setDecimals(3)
        self.iq_xmax.setRange(0.0, 100.0)
        self.iq_xmax.setSingleStep(0.05)
        self.iq_xmax.valueChanged.connect(self._draw_iq)
        iq_row.addWidget(self.iq_xmax)
        iq_row.addWidget(QLabel("ymax"))
        self.iq_ymax = QDoubleSpinBox()
        self.iq_ymax.setDecimals(4)
        self.iq_ymax.setRange(0.0, 1.0e12)
        self.iq_ymax.setSingleStep(1.0)
        self.iq_ymax.setSpecialValueText("auto")
        self.iq_ymax.setValue(0.0)
        self.iq_ymax.setToolTip(
            "0 = auto from the mean I(q) inside xmin–xmax. Set a value to lock the top."
        )
        self.iq_ymax.valueChanged.connect(self._draw_iq)
        iq_row.addWidget(self.iq_ymax)
        self.logy_btn = QPushButton("log Y")
        self.logy_btn.setCheckable(True)
        self.logy_btn.setChecked(True)
        self.logy_btn.setToolTip("Toggle log / linear Y on the mean I(q) plot")
        self.logy_btn.clicked.connect(self._draw_iq)
        iq_row.addWidget(self.logy_btn)
        self.iq_auto_btn = QPushButton("Auto axes")
        self.iq_auto_btn.setToolTip("Reset xmin/xmax to full q and ymax to auto")
        self.iq_auto_btn.clicked.connect(self._auto_iq_axes)
        iq_row.addWidget(self.iq_auto_btn)
        iq_row.addStretch(1)
        root.addLayout(iq_row)

        self.iq_figure = Figure(figsize=(6.2, 2.2), dpi=100)
        self.iq_canvas = FigureCanvasQTAgg(self.iq_figure)
        self.iq_canvas.setMinimumHeight(160)
        self.iq_ax = self.iq_figure.add_subplot(111)
        root.addWidget(self.iq_canvas, 1)

        self.status = QLabel(
            "Waiting for first map cell…  Click cells to multi-select; I(q) shows their mean."
        )
        root.addWidget(self.status)
        self._sync_q_controls()
        self.refresh()

    def stop_map(self):
        stop = getattr(self.panel, "stop_work", None)
        if callable(stop):
            stop()
            self.status.setText("Stop requested…")

    def clear_selection(self):
        self._selected.clear()
        self.refresh()

    def _detector(self):
        return "SECONDARY" if self.det_secondary.isChecked() else "PRIMARY"

    def _set_sum_enabled(self, on):
        for widget in self._sum_widgets:
            widget.setEnabled(bool(on))
        self.q_slider.setEnabled(not on)

    def _on_mode(self):
        self._set_sum_enabled(self.mode_sum.isChecked())
        self.refresh()

    def _on_slider(self, _value=None):
        self._update_q_label()
        self.refresh()

    def _cube_and_q(self):
        panel = self.panel
        if self._detector() == "SECONDARY":
            return getattr(panel, "iq_secondary", None), getattr(panel, "q_secondary", None)
        return getattr(panel, "iq_primary", None), getattr(panel, "q_primary", None)

    def _sync_q_controls(self):
        _cube, q = self._cube_and_q()
        if q is None or len(q) == 0:
            self.q_slider.setMaximum(0)
            self.q_label.setText("—")
            return
        q = np.asarray(q, dtype=float)
        self.q_slider.blockSignals(True)
        self.q_slider.setMaximum(max(int(q.size) - 1, 0))
        self.q_slider.blockSignals(False)
        self.qmin.blockSignals(True)
        self.qmax.blockSignals(True)
        qlo = float(np.nanmin(q))
        qhi = float(np.nanmax(q))
        self.qmin.setRange(qlo, qhi)
        self.qmax.setRange(qlo, qhi)
        if self.qmax.value() <= self.qmin.value() or self.qmax.value() > qhi or self.qmin.value() < qlo:
            self.qmin.setValue(qlo)
            self.qmax.setValue(float(q[min(q.size - 1, max(1, q.size // 10))]))
        self.qmin.blockSignals(False)
        self.qmax.blockSignals(False)
        # Keep I(q) x-limits in range; seed once when still at defaults.
        self.iq_xmin.blockSignals(True)
        self.iq_xmax.blockSignals(True)
        self.iq_xmin.setRange(qlo, qhi)
        self.iq_xmax.setRange(qlo, qhi)
        if self.iq_xmax.value() <= self.iq_xmin.value() or self.iq_xmax.value() > qhi or self.iq_xmin.value() < qlo:
            self.iq_xmin.setValue(qlo)
            self.iq_xmax.setValue(qhi)
        self.iq_xmin.blockSignals(False)
        self.iq_xmax.blockSignals(False)
        self._update_q_label()

    def _update_q_label(self):
        _cube, q = self._cube_and_q()
        if q is None or len(q) == 0:
            self.q_label.setText("—")
            return
        idx = int(self.q_slider.value())
        idx = max(0, min(idx, len(q) - 1))
        self.q_label.setText("%.4g nm^-1" % float(q[idx]))

    def map_image(self):
        cube, q = self._cube_and_q()
        if cube is None or q is None:
            return None
        if self.mode_sum.isChecked():
            return _sum_q_image(cube, q, float(self.qmin.value()), float(self.qmax.value()))
        idx = int(self.q_slider.value())
        idx = max(0, min(idx, cube.shape[2] - 1))
        return np.asarray(cube[:, :, idx], dtype=float)

    def _auto_iq_axes(self):
        _cube, q = self._cube_and_q()
        self.iq_ymax.blockSignals(True)
        self.iq_ymax.setValue(0.0)
        self.iq_ymax.blockSignals(False)
        if q is not None and len(q):
            q = np.asarray(q, dtype=float)
            self.iq_xmin.blockSignals(True)
            self.iq_xmax.blockSignals(True)
            self.iq_xmin.setValue(float(np.nanmin(q)))
            self.iq_xmax.setValue(float(np.nanmax(q)))
            self.iq_xmin.blockSignals(False)
            self.iq_xmax.blockSignals(False)
        self._draw_iq()

    def refresh(self):
        """Redraw the spatial map from the live cubes (GUI thread)."""
        self._sync_q_controls()
        if self._cbar is not None:
            try:
                self._cbar.remove()
            except Exception:
                pass
            self._cbar = None
        self.ax.clear()
        data = self.map_image()
        xs = getattr(self.panel, "scan_xs", None)
        ys = getattr(self.panel, "scan_ys", None)
        if data is None or xs is None or ys is None:
            self.ax.set_axis_off()
            self.ax.text(
                0.5, 0.5, "Waiting for scattering data…", ha="center", va="center",
                transform=self.ax.transAxes,
            )
            self.canvas.draw_idle()
            self._draw_iq()
            return
        xs = np.asarray(xs, dtype=float)
        ys = np.asarray(ys, dtype=float)
        dx = abs(float(xs[1] - xs[0])) if xs.size > 1 else 0.5
        dy = abs(float(ys[1] - ys[0])) if ys.size > 1 else dx
        extent = [
            float(xs[0]) - dx / 2.0,
            float(xs[-1]) + dx / 2.0,
            float(ys[0]) - dy / 2.0,
            float(ys[-1]) + dy / 2.0,
        ]
        cube, _q = self._cube_and_q()
        measured = int(np.sum(np.any(np.isfinite(cube), axis=2))) if cube is not None else 0
        total = int(data.size)
        sum_mode = self.mode_sum.isChecked()
        lo, hi, use_log = _map_limits(data, sum_mode=sum_mode)
        cmap = _lookup_cmap(self.cmap.currentText())
        cmap.set_bad("#222222")
        norm = None
        if use_log:
            from matplotlib.colors import LogNorm

            norm = LogNorm(vmin=lo, vmax=hi)
        image = self.ax.imshow(
            data, origin="lower", cmap=cmap, vmin=None if norm else lo, vmax=None if norm else hi,
            norm=norm, extent=extent, aspect="equal", interpolation="nearest",
        )
        self.ax.set_position(MAP_AXES_RECT)
        if self._cax is None or self._cax.figure is not self.figure:
            self._cax = self.figure.add_axes(MAP_CBAR_RECT)
        self._cax.clear()
        self._cax.set_axes_locator(None)
        self._cax.set_position(MAP_CBAR_RECT)
        self._cbar = self.figure.colorbar(image, cax=self._cax)
        self._cbar.set_label("I" if self.mode_slice.isChecked() else "sum I")
        self.ax.set_xlabel("X (mm)")
        self.ax.set_ylabel("Y (mm)")
        if self.mode_sum.isChecked():
            title = "%s  sum q=%.3g–%.3g nm^-1" % (self._detector(), self.qmin.value(), self.qmax.value())
        else:
            _c, q = self._cube_and_q()
            idx = int(self.q_slider.value())
            qv = float(q[idx]) if q is not None and len(q) else float("nan")
            title = "%s  q=%.4g nm^-1" % (self._detector(), qv)
        self.ax.set_title(title)
        for iy, ix in list(self._selected):
            if 0 <= iy < ys.size and 0 <= ix < xs.size:
                self.ax.add_patch(Rectangle(
                    (float(xs[ix]) - dx / 2.0, float(ys[iy]) - dy / 2.0),
                    dx, dy,
                    fill=False, edgecolor="white", linewidth=1.6,
                ))
        self.canvas.draw_idle()
        n_sel = len(self._selected)
        distance = getattr(self.panel, "scattering_distance_cm", None)
        _c, q = self._cube_and_q()
        q_note = ""
        if q is not None and len(q):
            q_note = "   |   q %.3g–%.3g nm^-1" % (float(q[0]), float(q[-1]))
        dist_note = "" if distance is None else ("   |   %g cm" % float(distance))
        self.status.setText(
            "%d / %d cells measured   |   %d selected for mean I(q)%s%s"
            % (measured, total, n_sel, dist_note, q_note)
        )
        self.setWindowTitle(
            "Scattering map%s" % ("" if distance is None else (" — %g cm" % float(distance)))
        )
        self._draw_iq()

    def _on_click(self, event):
        if event.inaxes is not self.ax or event.xdata is None or event.ydata is None:
            return
        xs = getattr(self.panel, "scan_xs", None)
        ys = getattr(self.panel, "scan_ys", None)
        if xs is None or ys is None:
            return
        xs = np.asarray(xs, dtype=float)
        ys = np.asarray(ys, dtype=float)
        ix = int(np.argmin(np.abs(xs - float(event.xdata))))
        iy = int(np.argmin(np.abs(ys - float(event.ydata))))
        cell = (iy, ix)
        if cell in self._selected:
            self._selected.discard(cell)
        else:
            self._selected.add(cell)
        self.refresh()

    def _draw_iq(self):
        self.iq_ax.clear()
        cube, q = self._cube_and_q()
        if cube is None or q is None or not self._selected:
            self.iq_ax.set_axis_off()
            self.iq_ax.text(
                0.5, 0.5, "Click map cells to select; I(q) shows their mean",
                ha="center", va="center", transform=self.iq_ax.transAxes,
            )
            self.iq_canvas.draw_idle()
            return
        q = np.asarray(q, dtype=float)
        curves = []
        for iy, ix in sorted(self._selected):
            if not (0 <= iy < cube.shape[0] and 0 <= ix < cube.shape[1]):
                continue
            curve = np.asarray(cube[iy, ix, :], dtype=float)
            if np.any(np.isfinite(curve)):
                curves.append(curve)
                self.iq_ax.plot(q, curve, color="#9bb7d4", lw=0.8, alpha=0.45)
        self.iq_ax.set_axis_on()
        mean = None
        if not curves:
            self.iq_ax.text(
                0.5, 0.5, "No I(q) yet in the selected cells",
                ha="center", va="center", transform=self.iq_ax.transAxes,
            )
        else:
            stacked = np.vstack(curves)
            mean = np.nanmean(stacked, axis=0)
            self.iq_ax.plot(q, mean, color="#1f77b4", lw=2.0, label="mean (%d)" % len(curves))
            self.iq_ax.legend(loc="best", fontsize=8)
        use_log = self.logy_btn.isChecked()
        if use_log:
            self.iq_ax.set_yscale("log")
        else:
            self.iq_ax.set_yscale("linear")
        xmin = float(self.iq_xmin.value())
        xmax = float(self.iq_xmax.value())
        if xmax > xmin:
            self.iq_ax.set_xlim(xmin, xmax)
            window = (q >= xmin) & (q <= xmax)
        else:
            window = np.ones(q.shape, dtype=bool)
        # Y limits from the mean line inside the visible q window (fallback: all curves).
        visible = []
        if mean is not None:
            piece = np.asarray(mean, dtype=float)[window]
            visible.append(piece[np.isfinite(piece)])
        if not any(v.size for v in visible):
            for curve in curves:
                piece = np.asarray(curve, dtype=float)[window]
                visible.append(piece[np.isfinite(piece)])
        joined = np.concatenate([v for v in visible if v.size]) if any(v.size for v in visible) else np.array([])
        manual_ymax = float(self.iq_ymax.value())
        if joined.size:
            if use_log:
                positive = joined[joined > 0]
                if positive.size:
                    floor = float(np.nanmin(positive)) * 0.7
                    peak = float(np.nanmax(positive))
                    hi = manual_ymax if manual_ymax > 0 else peak * 1.15
                    floor = max(floor, hi * 1e-8)
                    if hi > floor:
                        self.iq_ax.set_ylim(floor, hi)
            else:
                peak = float(np.nanmax(joined))
                hi = manual_ymax if manual_ymax > 0 else (peak * 1.08 if peak > 0 else 1.0)
                lo = float(np.nanmin(joined))
                if lo > 0:
                    lo = 0.0
                self.iq_ax.set_ylim(lo, hi if hi > lo else hi + 1.0)
        elif manual_ymax > 0:
            self.iq_ax.set_ylim(0.0 if not use_log else manual_ymax * 1e-6, manual_ymax)
        self.iq_ax.set_xlabel("q (nm^-1)")
        self.iq_ax.set_ylabel("I")
        self.iq_ax.set_title("%s  mean of %d cell(s)" % (self._detector(), len(curves)))
        self.iq_figure.tight_layout()
        self.iq_canvas.draw_idle()

    def save_to_session(self):
        from difra.gui.main_window_ext.technical.point_extras import (
            scattering_live_path,
            write_scattering_map,
            write_scattering_map_file,
        )

        live = None
        try:
            live = write_scattering_map_file(
                scattering_live_path(), self.panel, owner=self.panel.owner
            )
        except Exception as exc:
            QMessageBox.warning(self, "Scattering map", "Could not write live file:\n%s" % exc)
        try:
            path = write_scattering_map(self.panel.owner, self.panel)
        except Exception as exc:
            if live:
                QMessageBox.information(
                    self, "Scattering map",
                    "Wrote live file for the standalone viewer:\n%s\n\nSession save failed:\n%s"
                    % (live, exc),
                )
            else:
                QMessageBox.warning(self, "Scattering map", "Could not save:\n%s" % exc)
            return
        if path is None and live:
            QMessageBox.information(
                self, "Scattering map",
                "No open sample session.\nWrote live file for the standalone viewer:\n%s" % live,
            )
            return
        if path is None:
            QMessageBox.information(
                self, "Scattering map",
                "No open sample session, or no scattering cubes to save.",
            )
            return
        msg = "Saved scattering map to session:\n%s" % path
        if live:
            msg += "\n\nLive file:\n%s" % live
        QMessageBox.information(self, "Scattering map", msg)
