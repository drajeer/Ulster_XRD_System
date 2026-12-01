import logging
import sys
from pathlib import Path

from PyQt5.QtCore import Qt, QTimer
from PyQt5.QtWidgets import (
    QApplication,
    QButtonGroup,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSplitter,
    QStackedWidget,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

# Get logger for this module
logger = logging.getLogger(__name__)


def _enable_crash_log():
    """If a native library crashes the GUI, write every thread's Python stack to a file."""
    import faulthandler
    import os
    import time

    public = Path(os.environ.get("PUBLIC") or "C:/Users/Public")
    folder = public / "Documents" / "Diffra" / "Ulster_Copper_2" / "logs"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        handle = open(folder / "crash.log", "a", encoding="utf-8")
        handle.write("\n=== Diffra started %s (pid %d) ===\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), os.getpid()))
        handle.flush()
        faulthandler.enable(file=handle, all_threads=True)
        return handle
    except Exception:
        logger.debug("Crash log not enabled", exc_info=True)
        return None


_CRASH_LOG = _enable_crash_log()

try:
    # numexpr's MKL vector maths crashes Diffra inside pyFAI on this PC; use numpy there.
    from difra.gui.main_window_ext.technical.pyfai_numpy_only import use_numpy_in_pyfai

    use_numpy_in_pyfai()
except Exception:
    logger.warning("Could not switch pyFAI to numpy", exc_info=True)

from difra.gui.main_window_ext.drawing_extension import DrawingMixin
from difra.gui.main_window_ext.rotation_extension import RotationMixin
from difra.gui.main_window_ext.session_mixin import SessionMixin
from difra.gui.main_window_ext.shape_table_extension import ShapeTableMixin
from difra.gui.main_window_ext.state_saver_extension import StateSaverMixin
from difra.gui.main_window_ext.technical_measurements import (
    TechnicalMeasurementsMixin,
)
from difra.gui.main_window_ext.zone_measurements import ZoneMeasurementsMixin
from difra.gui.main_window_ext.zone_points_extension import ZonePointsMixin
from difra.gui.views.image_view import ImageView
from difra.gui.views.live_camera_view import LiveCameraView, SampleImageView
from difra.gui.views.main_window_basic import MainWindowBasic
from difra.hardware.hardware_control import HardwareController


class MainWindow(
    SessionMixin,
    RotationMixin,
    ShapeTableMixin,
    DrawingMixin,
    ZonePointsMixin,
    TechnicalMeasurementsMixin,
    ZoneMeasurementsMixin,
    StateSaverMixin,
    MainWindowBasic,
):

    def __init__(self, parent=None):
        logger.info("Initializing MainWindow")
        try:
            super().__init__(parent)
            logger.debug("MainWindow parent class initialized")
            
            self.state = {}
            
            # Enable animated dock widgets and make dividers more visible
            self.setDockOptions(
                QMainWindow.AnimatedDocks |
                QMainWindow.AllowTabbedDocks |
                QMainWindow.AllowNestedDocks
            )
            
            # Style the dock widget separators to be more visible and draggable
            self.setStyleSheet("""
                QMainWindow::separator {
                    background: #3daee9;
                    width: 6px;
                    height: 6px;
                }
                QMainWindow::separator:hover {
                    background: #2196F3;
                }
                QMainWindow::separator:horizontal {
                    width: 6px;
                }
                QMainWindow::separator:vertical {
                    height: 6px;
                }
            """)
            
            logger.debug("Setting up main layout...")
            self.setup_main_layout()
            logger.debug("Main layout created")
            
            self.measurement_widgets = {}
            
            logger.debug("Creating shape table...")
            self.create_shape_table()
            logger.debug("Shape table created")

            # 1. Create the Zone Measurements dock (right bottom)
            logger.debug("Creating technical panel...")
            self.create_technical_panel()  # this defines self.measDock
            logger.debug("Technical panel created")
            try:
                reconcile_technical = getattr(
                    self,
                    "reconcile_startup_technical_containers",
                    None,
                )
                if callable(reconcile_technical):
                    reconcile_technical()
            except Exception as e:
                logger.warning(
                    "Failed to reconcile startup technical containers: %s",
                    e,
                    exc_info=True,
                )

            logger.debug("Creating the measurement points dock...")
            self.create_zone_points_widget()
            points_dock = getattr(self, "measurementPointsDock", None)
            if (
                getattr(self, "measDock", None) is not None
                and getattr(self, "zoneMeasurementsDock", None) is not None
            ):
                if points_dock is not None:
                    self.splitDockWidget(self.measDock, points_dock, Qt.Horizontal)
                    self.splitDockWidget(
                        points_dock, self.zoneMeasurementsDock, Qt.Horizontal
                    )
                    try:
                        self.resizeDocks(
                            [self.measDock, points_dock, self.zoneMeasurementsDock],
                            [420, 320, 700],
                            Qt.Horizontal,
                        )
                    except Exception:
                        pass
                else:
                    self.splitDockWidget(
                        self.measDock, self.zoneMeasurementsDock, Qt.Horizontal
                    )
            from difra.gui.main_window_ext.technical.operator_mode import operator_mode

            if operator_mode():
                if getattr(self, "measDock", None) is not None:
                    self.measDock.hide()
                if points_dock is not None:
                    points_dock.hide()
            else:
                if getattr(self, "measDock", None) is not None:
                    self.measDock.show()
                view_menu = self.menuBar().addMenu("View")
                if getattr(self, "measDock", None) is not None:
                    view_menu.addAction(self.measDock.toggleViewAction())
                if points_dock is not None:
                    view_menu.addAction(points_dock.toggleViewAction())
            logger.debug("Dock widgets split")

            try:
                logger.debug("Starting archive mirror sync timer...")
                self.setup_archive_mirror_sync()
                logger.debug("Archive mirror sync timer ready")
            except Exception as e:
                logger.warning(f"Failed to start archive mirror sync: {e}", exc_info=True)

            # 4. The rest as before...
            logger.debug("Photo drawing tools are not on the toolbar")

            detector_tabs_enabled = False
            try:
                detector_tabs_enabled = bool(
                    hasattr(self, "_are_detector_param_tabs_enabled")
                    and self._are_detector_param_tabs_enabled()
                )
            except Exception:
                detector_tabs_enabled = False

            if detector_tabs_enabled:
                logger.debug("Loading default masks and ponis...")
                self.load_default_masks_and_ponis()
                logger.debug("Default masks and ponis loaded")
            else:
                self.masks = {}
                self.ponis = {}
                self.poni_files = {}
                logger.debug("Detector tabs disabled; skipping default masks/ponis preload")
            try:
                from difra.gui.main_window_ext.technical.agbh_20mm_poni import install_accepted_ponis

                install_accepted_ponis(self)
            except Exception:
                logger.warning("Could not load the last accepted PONIs", exc_info=True)
            
            # Set a callback so that when shapes change, the shape table updates.
            self.image_view.shape_updated_callback = self.update_shape_table

            # If DEV mode, auto-open default image
            logger.debug("Checking dev mode...")
            self.check_dev_mode()

            # Enable periodic autosave of state
            try:
                logger.debug("Setting up auto-save (interval=5000ms)...")
                self.setup_auto_save(interval=5000)
                logger.info("Auto-save enabled")
            except Exception as e:
                logger.warning(f"Failed to start autosave: {e}", exc_info=True)
                print(f"Warning: failed to start autosave: {e}")
            
            logger.info("MainWindow initialization complete")
            app = QApplication.instance()
            if app is not None:
                try:
                    app.aboutToQuit.connect(self._shutdown_isg250)
                except Exception:
                    logger.debug("Could not connect aboutToQuit for ISG250", exc_info=True)
            
        except Exception as e:
            logger.error(f"Error during MainWindow initialization: {e}", exc_info=True)
            raise

    def setup_main_layout(self):
        try:
            logger.debug("Creating central widget...")
            central = QWidget()
            self.setCentralWidget(central)
            self.main_layout = QVBoxLayout(central)
            logger.debug("Central widget and layout created")
            self._ensure_dev_mode_banner()
            self._set_dev_mode_banner_active(bool(self.config.get("DEV", False)))

            from difra.gui.main_window_ext.technical.transmission_map_window import (
                TransmissionMapWindow,
            )

            logger.debug("Creating detector view, camera, and transmission map...")
            from difra.gui.main_window_ext.technical.detector_view_window import (
                DetectorViewWindow,
            )

            self.live_camera = LiveCameraView(self)
            self.transmission_map_window = TransmissionMapWindow(self)
            self.detector_view = DetectorViewWindow(self.transmission_map_window)
            self.transmission_map_window.detector_window = self.detector_view
            self.left_view_stack = QStackedWidget()
            self.left_view_stack.addWidget(self.detector_view)
            self.left_view_stack.addWidget(self.live_camera)
            self.sample_image_view = SampleImageView(self)
            self.sample_image_view.source = self.transmission_map_window.gallery_images
            self.left_view_stack.addWidget(self.sample_image_view)
            left = QWidget()
            left_layout = QVBoxLayout(left)
            left_layout.setContentsMargins(0, 0, 0, 0)
            switch = QHBoxLayout()
            self.detector_view_btn = QPushButton("Detector")
            self.camera_view_btn = QPushButton("Camera")
            self.images_view_btn = QPushButton("Images")
            self.images_view_btn.setCheckable(True)
            self.detector_view_btn.setCheckable(True)
            self.camera_view_btn.setCheckable(True)
            self.detector_view_btn.setChecked(True)
            self._left_view_group = QButtonGroup(self)
            self._left_view_group.setExclusive(True)
            self._left_view_group.addButton(self.detector_view_btn)
            self._left_view_group.addButton(self.camera_view_btn)
            self._left_view_group.addButton(self.images_view_btn)
            self.detector_view_btn.clicked.connect(self.show_left_detector)
            self.camera_view_btn.clicked.connect(self.show_left_camera)
            self.images_view_btn.clicked.connect(self.show_left_images)
            switch.addWidget(self.detector_view_btn)
            switch.addWidget(self.camera_view_btn)
            switch.addWidget(self.images_view_btn)
            switch.addSpacing(16)
            self._working_distance_buttons = {}
            self._working_distance_group = QButtonGroup(self)
            self._working_distance_group.setExclusive(True)
            from difra.gui.main_window_ext.technical.operator_mode import operator_mode

            operator = operator_mode()
            for cm in (2.0, 17.0):
                button = QPushButton("%g cm" % cm)
                button.setCheckable(True)
                button.setToolTip("Working distance: selects this distance's ROI (setup roi_by_distance_cm)")
                button.clicked.connect(lambda _checked=False, value=cm: self.set_working_distance(value))
                self._working_distance_group.addButton(button)
                self._working_distance_buttons[cm] = button
                if not operator:
                    switch.addWidget(button)
            switch.addSpacing(16)
            self.disk_viewer_btn = QPushButton("Disk Viewer")
            self.disk_viewer_btn.setToolTip("Open a saved disk: maps, points, I(q), photos and technical scans")
            self.disk_viewer_btn.clicked.connect(self.open_disk_viewer_window)
            switch.addWidget(self.disk_viewer_btn)
            if operator:
                self.disk_viewer_btn.hide()
            switch.addSpacing(16)
            self._build_isg250_controls(switch)
            switch.addStretch(1)
            if operator:
                top = QWidget()
                top_layout = QHBoxLayout(top)
                top_layout.setContentsMargins(8, 4, 8, 0)
                top_layout.addLayout(switch)
                self.main_layout.addWidget(top)
                left_layout.addWidget(self.left_view_stack, 1)
                self._install_operator_grid(left)
            else:
                left_layout.addLayout(switch)
                left_layout.addWidget(self.left_view_stack, 1)
                splitter = QSplitter(Qt.Horizontal, central)
                splitter.addWidget(left)
                splitter.addWidget(self.transmission_map_window)
                splitter.setStretchFactor(0, 1)
                splitter.setStretchFactor(1, 1)
                splitter.setSizes([800, 800])
                self.main_layout.addWidget(splitter, 1)
                splitter.setChildrenCollapsible(False)
            try:
                from difra.gui.main_window_ext.technical.bad_pixel_mask import set_combine_gap, set_mask_config

                logger.info("Detector gap: %d px (setup detector_gap_px)", set_combine_gap(self.config))
                logger.info("Bad-pixel masks: %s", set_mask_config(self.config))
            except Exception:
                logger.warning("Could not read detector_gap_px", exc_info=True)
            self.detector_view.start_live()
            from difra.gui.main_window_ext.technical.distance_settings import (
                default_working_distance_cm,
            )

            self.set_working_distance(default_working_distance_cm(self.config))
            # Kept off-screen so existing measurement bookkeeping still has a scene.
            self.image_view = ImageView(self)
            self.image_view.hide()
            logger.debug("Detector and transmission map added side by side")
            try:
                from difra.gui.main_window_ext.technical.fixed_layout import keep_pinned

                # Changing label text (status, stats, titles…) must never resize the window.
                if not operator:
                    splitter.setChildrenCollapsible(False)
                keep_pinned(self)
            except Exception:
                logger.warning("Could not fix the window layout", exc_info=True)

            logger.debug("Creating tabs widget...")
            self.tabs = QTabWidget()
            # self.main_layout.addWidget(self.tabs)

            logger.debug(f"Initializing HardwareController with config: {self.config}")
            self.hardware_controller = HardwareController(self.config)
            logger.debug("HardwareController initialized")

            # Initialize SessionManager
            logger.debug("Initializing SessionManager...")
            self.init_session_manager()
            logger.debug("SessionManager initialized")

        except Exception as e:
            logger.error(f"Error in setup_main_layout: {e}", exc_info=True)
            raise

    def _install_operator_grid(self, image_cell):
        """Operator: detector, I(q) and map in one row. The log dock stays below."""
        from PyQt5.QtWidgets import QSizePolicy

        from difra.gui.main_window_ext.technical.operator_style import mark_primary

        host = QWidget()
        column = QVBoxLayout(host)
        column.setContentsMargins(8, 8, 8, 8)
        column.setSpacing(8)

        row = QHBoxLayout()
        row.setSpacing(8)
        image_cell.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        row.addWidget(image_cell, 1)
        iq = getattr(self.detector_view, "iq_panel", None)
        if iq is not None:
            iq.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
            row.addWidget(iq, 1)
        self.transmission_map_window.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        row.addWidget(self.transmission_map_window, 1)
        column.addLayout(row, 1)

        bar = QHBoxLayout()
        bar.setSpacing(8)
        for cm in (2.0, 17.0):
            button = self._working_distance_buttons[cm]
            button.setMinimumHeight(36)
            bar.addWidget(button)
        scan = self.transmission_map_window.scan_disk_btn
        scan.setMinimumHeight(36)
        mark_primary(scan, "play")
        bar.addWidget(scan)
        bar.addWidget(self.transmission_map_window.stage_panel, 1)
        column.addLayout(bar)

        self.main_layout.addWidget(host, 1)

    def open_disk_viewer_window(self):
        """Disk Viewer: pick a saved disk (shows the newest one's list)."""
        from difra.gui.main_window_ext.technical.disk_viewer import open_disk_viewer

        try:
            window = open_disk_viewer(self)
            if window is not None and getattr(window, "index", None) is None and hasattr(window, "choose_disk"):
                window.choose_disk()
        except Exception as exc:
            logger.warning("Could not open the Disk Viewer", exc_info=True)
            QMessageBox.warning(self, "Disk Viewer", "Could not open the Disk Viewer:\n\n%s" % exc)

    def _build_isg250_controls(self, switch):
        """Shutter toggle + Power up / Power down (ISG250)."""
        self.isg250 = None
        self._isg250_poll = None
        self.shutter_btn = QPushButton("CLOSED")
        self.shutter_btn.setCheckable(True)
        self.shutter_btn.setMinimumWidth(88)
        self.shutter_btn.setMinimumHeight(28)
        self.shutter_btn.setEnabled(False)
        self.shutter_btn.setToolTip(
            "ISG250 shutter (Port A). Red = OPEN, green = CLOSED. "
            "Close IuS_Control before Diffra connects. Shift+click to force."
        )
        self.shutter_btn.clicked.connect(self._on_shutter_toggled)
        self._refresh_shutter_button_style()
        self.power_up_btn = QPushButton("Power up")
        self.power_up_btn.setEnabled(False)
        self.power_up_btn.setToolTip("Ramp to 50 kV / 1000 uA over ~2 minutes")
        self.power_up_btn.clicked.connect(self._on_power_up)
        self.power_down_btn = QPushButton("Power down")
        self.power_down_btn.setEnabled(False)
        self.power_down_btn.setToolTip("Ramp to Idle 20 kV / 100 uA over ~2 minutes")
        self.power_down_btn.clicked.connect(self._on_power_down)
        self.isg250_label = QLabel("X-ray: —")
        self.isg250_label.setStyleSheet("color: #555;")
        switch.addWidget(self.shutter_btn)
        switch.addWidget(self.power_up_btn)
        switch.addWidget(self.power_down_btn)
        switch.addWidget(self.isg250_label)

    def _refresh_shutter_button_style(self):
        """Open = loud red; closed = green. Matches checked state."""
        btn = getattr(self, "shutter_btn", None)
        if btn is None:
            return
        open_ = bool(btn.isChecked())
        if open_:
            btn.setText("OPEN")
            btn.setStyleSheet(
                "QPushButton {"
                " background-color: #d32f2f;"
                " color: white;"
                " font-weight: 800;"
                " border: 2px solid #b71c1c;"
                " border-radius: 4px;"
                " padding: 4px 12px;"
                "}"
                "QPushButton:disabled {"
                " background-color: #ef9a9a;"
                " color: #fff8f8;"
                " border-color: #e57373;"
                "}"
                "QPushButton:checked {"
                " background-color: #d32f2f;"
                " color: white;"
                "}"
            )
        else:
            btn.setText("CLOSED")
            btn.setStyleSheet(
                "QPushButton {"
                " background-color: #2e7d32;"
                " color: white;"
                " font-weight: 700;"
                " border: 2px solid #1b5e20;"
                " border-radius: 4px;"
                " padding: 4px 12px;"
                "}"
                "QPushButton:disabled {"
                " background-color: #a5d6a7;"
                " color: #f1f8f1;"
                " border-color: #81c784;"
                "}"
            )

    def _isg250_log(self, text):
        if hasattr(self, "_append_hw_log"):
            self._append_hw_log(text)
        else:
            logger.info("%s", text)

    def _shutdown_isg250(self):
        """Close shutter and release FTDI on quit / window close."""
        try:
            from difra.hardware.isg250 import close_shutter_best_effort

            close_shutter_best_effort()
        except Exception:
            logger.debug("ISG250 best-effort shutter close failed", exc_info=True)
        poll = getattr(self, "_isg250_poll", None)
        if poll is not None:
            try:
                poll.stop()
            except Exception:
                pass
        ctrl = getattr(self, "isg250", None)
        if ctrl is not None:
            try:
                ctrl.close()
            except Exception:
                logger.debug("ISG250 close on shutdown failed", exc_info=True)
            self.isg250 = None

    def closeEvent(self, event):
        try:
            self._shutdown_isg250()
        except Exception:
            logger.debug("ISG250 shutdown in closeEvent failed", exc_info=True)
        super().closeEvent(event)

    def _set_isg250_controls_enabled(self, on):
        for btn in (
            getattr(self, "shutter_btn", None),
            getattr(self, "power_up_btn", None),
            getattr(self, "power_down_btn", None),
        ):
            if btn is not None:
                btn.setEnabled(bool(on))
        self._refresh_shutter_button_style()

    def _on_shutter_toggled(self, checked):
        from PyQt5.QtWidgets import QApplication

        ctrl = getattr(self, "isg250", None)
        if ctrl is None or not ctrl.connected:
            self.shutter_btn.blockSignals(True)
            self.shutter_btn.setChecked(False)
            self.shutter_btn.blockSignals(False)
            return
        # Shift+click forces open even if HV/remote look off (same as isg250_shutter.py).
        force = bool(QApplication.keyboardModifiers() & Qt.ShiftModifier)
        try:
            ctrl.set_shutter(bool(checked), force=force)
            self._refresh_shutter_button_style()
        except Exception as exc:
            QMessageBox.warning(self, "Shutter", str(exc))
            self.shutter_btn.blockSignals(True)
            self.shutter_btn.setChecked(not checked)
            self.shutter_btn.blockSignals(False)
            self._refresh_shutter_button_style()

    def _on_power_up(self):
        ctrl = getattr(self, "isg250", None)
        if ctrl is None or not ctrl.connected:
            return
        if ctrl.ramping:
            QMessageBox.information(self, "Power up", "A ramp is already running.")
            return
        settings = ctrl.settings
        max_kv, max_ua = settings["max"]
        watts = max_kv * max_ua / 1000.0
        reply = QMessageBox.question(
            self,
            "Power up",
            "Start at Idle %.0f kV / %.0f uA, then ramp to %.0f kV / %.0f uA "
            "(%.0f W) over about %.0f s.\n\n"
            "Not a substitute for tube warm-up after a long idle."
            % (
                settings["idle"][0],
                settings["idle"][1],
                max_kv,
                max_ua,
                watts,
                settings["ramp_duration_s"],
            ),
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        try:
            ctrl.go_max()
            self._set_isg250_controls_enabled(False)
            self.shutter_btn.setEnabled(True)
        except Exception as exc:
            QMessageBox.warning(self, "Power up", str(exc))

    def _on_power_down(self):
        ctrl = getattr(self, "isg250", None)
        if ctrl is None or not ctrl.connected:
            return
        if ctrl.ramping:
            QMessageBox.information(self, "Power down", "A ramp is already running.")
            return
        settings = ctrl.settings
        idle_kv, idle_ua = settings["idle"]
        reply = QMessageBox.question(
            self,
            "Power down",
            "Ramp to Idle %.0f kV / %.0f uA over about %.0f s?"
            % (idle_kv, idle_ua, settings["ramp_duration_s"]),
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.Yes,
        )
        if reply != QMessageBox.Yes:
            return
        try:
            ctrl.go_idle()
            self._set_isg250_controls_enabled(False)
            self.shutter_btn.setEnabled(True)
        except Exception as exc:
            QMessageBox.warning(self, "Power down", str(exc))

    def _poll_isg250(self):
        ctrl = getattr(self, "isg250", None)
        if ctrl is None or not ctrl.connected:
            return
        try:
            ctrl.keepalive()
            status = ctrl.poll_status()
        except Exception:
            return
        if not status:
            return
        closed = status.get("shutter_closed", True)
        hv = status.get("hv", False)
        remote = status.get("remote", False)
        ramping = status.get("ramping", False)
        kv = status.get("kv", 0.0)
        ua = status.get("ua", 0.0)
        parts = []
        parts.append("OPEN" if not closed else "closed")
        parts.append("HV" if hv else "HV off")
        if not remote:
            parts.append("LOCAL")
        if ramping:
            parts.append("ramping %.0f/%.0f" % (kv, ua))
        elif kv or ua:
            parts.append("%.0f kV / %.0f uA" % (kv, ua))
        self.isg250_label.setText("X-ray: " + ", ".join(parts))
        self.shutter_btn.blockSignals(True)
        self.shutter_btn.setChecked(not closed)
        self.shutter_btn.blockSignals(False)
        self._refresh_shutter_button_style()
        # Re-enable power buttons when ramp finishes.
        if not ramping:
            self.power_up_btn.setEnabled(True)
            self.power_down_btn.setEnabled(True)
            self.shutter_btn.setEnabled(remote or True)

    def set_working_distance(self, distance_cm):
        """2 cm or 17 cm: ROI, I(q) bin width, last-used PONIs, and He tube."""
        from difra.gui.main_window_ext.technical.distance_settings import nearest_distance

        cm = nearest_distance(distance_cm)
        previous = getattr(self, "working_distance_cm", None)
        switched = previous is None or abs(float(previous) - float(cm)) > 0.05
        # Keep the active PRIMARY/SECONDARY as last-used for the distance we leave.
        if switched and previous is not None:
            prev_cm = nearest_distance(previous)
            current = getattr(self, "ponis", None) or {}
            texts = {}
            for alias in ("PRIMARY", "SECONDARY"):
                text = current.get(alias)
                if isinstance(text, str) and text.strip():
                    texts[alias] = text
            if texts:
                if not isinstance(getattr(self, "ponis_by_distance", None), dict):
                    self.ponis_by_distance = {}
                self.ponis_by_distance[float(prev_cm)] = texts
        self.working_distance_cm = cm
        button = getattr(self, "_working_distance_buttons", {}).get(cm)
        if button is not None:
            button.setChecked(True)
        view = getattr(self, "detector_view", None)
        if view is not None:
            view.apply_distance_roi(cm)
        try:
            from difra.gui.main_window_ext.technical.agbh_20mm_poni import set_iq_bin_width

            width = set_iq_bin_width(self.config, cm)
            logger.info("I(q) bin width: %g nm^-1 at %g cm", width, cm)
        except Exception:
            logger.warning("Could not set iq_bin_width for %g cm", cm, exc_info=True)
        # Swap to the last-used (or last-accepted) PRIMARY/SECONDARY for this distance.
        apply_ponis = getattr(self, "_apply_ponis_for_working_distance", None)
        if callable(apply_ponis):
            try:
                if apply_ponis(cm):
                    logger.info("Applied last-used PONIs for %g cm", cm)
                elif switched:
                    logger.info("No last-used PONI cached for %g cm", cm)
                view = getattr(self, "detector_view", None)
                if view is not None and hasattr(view, "refresh_iq"):
                    view.refresh_iq()
            except Exception:
                logger.warning("Could not apply cached PONIs for %g cm", cm, exc_info=True)
        # He tube follows working distance once COM12 is ready (same as he_tube.py).
        if switched:
            self._apply_he_tube_for_distance(cm)

    def _apply_he_tube_for_distance(self, distance_cm):
        """Background: He out at 2 cm, He in at 17 cm (no-op until He tube has homed)."""
        import threading

        self._distance_move_stop = False
        self._he_tube_distance_error = None
        self._he_tube_distance_note = None
        self._he_tube_distance_pending = False
        self._he_tube_distance_thread = None
        panel = getattr(self, "transmission_map_window", None)
        if panel is None or not getattr(panel, "_he_tube_ready", False):
            self._he_tube_distance_note = "He tube is not ready, so it was not moved."
            return
        motor = getattr(panel, "motor", None)
        if motor is None or not getattr(motor, "connected", False):
            self._he_tube_distance_note = "He tube motor is not connected, so it was not moved."
            return

        def worker():
            try:
                from difra.gui.main_window_ext.technical.he_tube_stage import move_for_distance

                def status(text):
                    if hasattr(panel, "_set_status"):
                        panel._set_status(text)
                    if hasattr(self, "_append_hw_log"):
                        self._append_hw_log(text)

                def stopped():
                    return bool(getattr(self, "_distance_move_stop", False))

                try:
                    pos = move_for_distance(
                        motor,
                        distance_cm,
                        config=getattr(self, "config", None),
                        pos=getattr(panel, "_he_tube_pos", None),
                        on_status=status,
                        stop=stopped,
                    )
                except Exception as first:
                    if stopped() or "busy" in str(first):
                        raise
                    # Same recovery as a failed startup: restart COM12, home, 2 cm, then go on.
                    status("He tube move failed (%s). Restarting COM12, homing, then 2 cm." % first)
                    from difra.gui.main_window_ext.technical.he_tube_stage import recover_and_move

                    panel._he_tube_pos = None
                    # The COM12 restart may reset the board and free the rotation motor:
                    # the disk angle is no longer trusted until it is homed again.
                    panel.rotation_deg = None
                    self._he_tube_recovered = True
                    try:
                        pos = recover_and_move(
                            motor,
                            distance_cm,
                            config=getattr(self, "config", None),
                            on_status=status,
                            stop=stopped,
                        )
                    except Exception as second:
                        panel._he_tube_ready = False
                        raise RuntimeError(
                            "%s; recovery failed: %s" % (first, second)
                        ) from second
                if pos is not None:
                    panel._he_tube_pos = pos
            except Exception as exc:
                self._he_tube_distance_error = exc
                logger.warning("He tube move for %g cm failed: %s", distance_cm, exc, exc_info=True)
                if hasattr(self, "_append_hw_log"):
                    self._append_hw_log("He tube move failed: %s" % exc)
            finally:
                self._he_tube_distance_pending = False

        thread = threading.Thread(target=worker, name="he-tube-distance", daemon=True)
        self._he_tube_distance_thread = thread
        self._he_tube_distance_pending = True
        thread.start()

    def wait_he_tube_distance_move(self, timeout_s=300.0):
        """Block until the latest He-tube distance move finishes (worker-thread safe).

        Call after set_working_distance on the GUI thread. Raises RuntimeError on
        failure, stop, or timeout.
        """
        import time

        thread = getattr(self, "_he_tube_distance_thread", None)
        if thread is None or not thread.is_alive():
            note = getattr(self, "_he_tube_distance_note", None)
            if note:
                logger.info("He tube distance: %s", note)
            err = getattr(self, "_he_tube_distance_error", None)
            if err is not None:
                raise RuntimeError("He tube move failed: %s" % err)
            return
        deadline = time.time() + float(timeout_s)
        while thread.is_alive():
            if getattr(self, "_distance_move_stop", False):
                thread.join(timeout=5.0)
                raise RuntimeError("He tube move stopped")
            left = deadline - time.time()
            if left <= 0:
                self._distance_move_stop = True
                thread.join(timeout=5.0)
                raise RuntimeError("He tube move timed out after %.0f s" % timeout_s)
            thread.join(timeout=min(0.5, left))
        err = getattr(self, "_he_tube_distance_error", None)
        if err is not None:
            raise RuntimeError("He tube move failed: %s" % err)

    def show_left_detector(self):
        self.detector_view_btn.setChecked(True)
        self.live_camera.set_running(False)
        self.left_view_stack.setCurrentWidget(self.detector_view)
        self.detector_view.start_live()

    def show_left_camera(self):
        self.camera_view_btn.setChecked(True)
        self.detector_view.stop_live()
        self.left_view_stack.setCurrentWidget(self.live_camera)
        self.live_camera.set_running(True)

    def _show_images_page(self):
        self.images_view_btn.setChecked(True)
        self.detector_view.stop_live()
        self.live_camera.set_running(False)
        self.left_view_stack.setCurrentWidget(self.sample_image_view)

    def show_left_images(self):
        """Images button: every disk image taken (this run, or the last Scan Disk's saved ones)."""
        self._show_images_page()
        self.sample_image_view.show_gallery()

    def show_sample_image(self, title, frame):
        self.sample_image_view.show_image(title, frame)
        self._show_images_page()

    def refresh_sample_images(self):
        """New disk images were taken: update the gallery if it is on screen."""
        if self.left_view_stack.currentWidget() is self.sample_image_view:
            self.sample_image_view.refresh()
