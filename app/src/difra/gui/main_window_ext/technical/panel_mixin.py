import logging
from pathlib import Path

from difra.gui.main_window_ext.technical.helpers import _get_default_folder

logger = logging.getLogger(__name__)


def _tm():
    from difra.gui.main_window_ext import technical_measurements as tm

    return tm


class TechnicalPanelMixin:
    def create_technical_panel(self):
        tm = _tm()
        self.aux_counter = 0
        super().create_zone_measurements()

        self.continuous_movement_controller = None
        self._initialize_continuous_movement_controller()

        title = "Technical Measurements"
        self.measDock = tm.QDockWidget(title, self)
        self.measDock.setObjectName("TechnicalMeasurementsDock")
        self.measDock.setAllowedAreas(
            tm.Qt.LeftDockWidgetArea
            | tm.Qt.RightDockWidgetArea
            | tm.Qt.BottomDockWidgetArea
        )

        container = tm.QWidget()
        outer = tm.QVBoxLayout(container)
        outer.setContentsMargins(6, 4, 6, 4)
        outer.setSpacing(6)

        try:
            from PyQt5.QtGui import QFont

            control_font = QFont()
            control_font.setPointSize(9)
            container.setFont(control_font)
        except Exception:
            import logging
            logging.getLogger(__name__).debug(
                "Suppressed exception in panel_mixin.py",
                exc_info=True,
            )

        it_layout = tm.QHBoxLayout()
        it_layout.setSpacing(8)
        it_layout.addWidget(tm.QLabel("Integration Time (s):"))
        self.integrationTimeSpin = tm.QDoubleSpinBox()
        self.integrationTimeSpin.setDecimals(6)
        self.integrationTimeSpin.setRange(1e-6, 1e4)
        self.integrationTimeSpin.setSingleStep(1e-6)
        self.integrationTimeSpin.setValue(1.0)
        self.integrationTimeSpin.setMinimumWidth(120)
        self.integrationTimeSpin.setMaximumWidth(160)
        it_layout.addWidget(self.integrationTimeSpin)

        it_layout.addWidget(tm.QLabel("Frames:"))
        self.captureFramesSpin = tm.QSpinBox()
        self.captureFramesSpin.setRange(1, 1_000_000)
        self.captureFramesSpin.setValue(1)
        self.captureFramesSpin.setMinimumWidth(90)
        self.captureFramesSpin.setMaximumWidth(120)
        self.captureFramesSpin.setToolTip(
            "Capture N frames at the given integration time; frames will be averaged into a single final image"
        )
        it_layout.addWidget(self.captureFramesSpin)
        it_layout.addStretch(1)

        outer.addLayout(it_layout)

        cm_layout = tm.QHBoxLayout()
        cm_layout.setSpacing(8)
        self.moveContinuousCheck = tm.QCheckBox("Move Continuous (AgBH)")
        self.moveContinuousCheck.setToolTip(
            "Enable continuous circular movement during AgBH measurements to smooth out sample inconsistencies"
        )
        cm_layout.addWidget(self.moveContinuousCheck)

        cm_layout.addWidget(tm.QLabel("Radius (mm):"))
        self.movementRadiusSpin = tm.QDoubleSpinBox()
        self.movementRadiusSpin.setRange(0.1, 10.0)
        self.movementRadiusSpin.setSingleStep(0.1)
        self.movementRadiusSpin.setValue(2.0)
        self.movementRadiusSpin.setDecimals(1)
        self.movementRadiusSpin.setMinimumWidth(90)
        self.movementRadiusSpin.setMaximumWidth(120)
        self.movementRadiusSpin.setToolTip(
            "Maximum radius for continuous movement pattern (decreases during measurement)"
        )
        cm_layout.addWidget(self.movementRadiusSpin)
        cm_layout.addStretch(1)

        outer.addLayout(cm_layout)

        fld = tm.QHBoxLayout()
        fld.setContentsMargins(0, 0, 0, 0)
        fld.setSpacing(8)
        self.saveFolderLabel = tm.QLabel("Save Folder:")
        fld.addWidget(self.saveFolderLabel)
        self.folderLE = tm.QLineEdit()
        default_folder = _get_default_folder(self.config if hasattr(self, "config") else None)
        self.folderLE.setText(default_folder)
        self.folderLE.setFixedWidth(300)
        self.folderLE.editingFinished.connect(self._on_technical_folder_changed)

        fld.addWidget(self.folderLE)
        b = tm.QPushButton("Browse…")
        b.setFixedWidth(150)
        b.clicked.connect(self._browse_folder)
        self.folderBrowseBtn = b
        fld.addWidget(b)
        fld.addStretch(1)
        outer.addLayout(fld)

        row = tm.QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        self.auxBtn = tm.QPushButton("Measure")
        self.auxBtn.clicked.connect(self.measure_aux)
        row.addWidget(self.auxBtn)

        self._aux_status = tm.QLabel("")
        row.addWidget(self._aux_status)
        self._aux_timer = tm.QTimer(self)
        self._aux_timer.setInterval(200)
        self._aux_timer.timeout.connect(self._update_aux_status)

        self.auxNameLE = tm.QLineEdit()
        self.auxNameLE.setPlaceholderText("Measurement name (for metadata generation)")
        self.auxNameLE.setToolTip(
            "Enter name for auxiliary measurement - used for metadata file generation"
        )
        self.auxNameLE.setFixedWidth(300)
        row.addWidget(self.auxNameLE)
        row.addStretch(1)
        outer.addLayout(row)

        self.auxTable = tm.QTableWidget()
        self.auxTable.setColumnCount(4)
        self.auxTable.installEventFilter(self)
        self.auxTable.setHorizontalHeaderLabels(["Primary", "File", "Type", "Alias"])

        self.auxTable.verticalHeader().setVisible(False)
        self.auxTable.setAlternatingRowColors(True)
        try:
            from PyQt5.QtGui import QFont
            from PyQt5.QtWidgets import QHeaderView

            header = self.auxTable.horizontalHeader()
            header.setSectionResizeMode(0, QHeaderView.Fixed)
            header.setSectionResizeMode(1, QHeaderView.Interactive)
            header.setSectionResizeMode(2, QHeaderView.Fixed)
            header.setSectionResizeMode(3, QHeaderView.Fixed)
            header.setStretchLastSection(False)

            self.auxTable.setColumnWidth(0, 60)
            self.auxTable.setColumnWidth(1, 220)
            self.auxTable.setColumnWidth(2, 60)
            self.auxTable.setColumnWidth(3, 60)

            font = QFont()
            font.setPointSize(9)
            self.auxTable.setFont(font)

            self.auxTable.verticalHeader().setDefaultSectionSize(24)
        except Exception:
            import logging
            logging.getLogger(__name__).debug(
                "Suppressed exception in panel_mixin.py",
                exc_info=True,
            )
        self.auxTable.setSelectionBehavior(self.auxTable.SelectRows)
        self.auxTable.setSelectionMode(self.auxTable.ExtendedSelection)
        self.auxTable.cellClicked.connect(self._handle_aux_table_cell_clicked)
        self.auxTable.cellDoubleClicked.connect(
            self._handle_aux_table_cell_double_clicked
        )
        outer.addWidget(self.auxTable)

        actions_layout = tm.QVBoxLayout()
        actions_layout.setContentsMargins(0, 0, 0, 0)
        actions_layout.setSpacing(4)

        actions_top_row = tm.QHBoxLayout()
        actions_top_row.setContentsMargins(0, 0, 0, 0)
        actions_top_row.setSpacing(4)

        actions_bottom_row = tm.QHBoxLayout()
        actions_bottom_row.setContentsMargins(0, 0, 0, 0)
        actions_bottom_row.setSpacing(4)

        self.new_h5_btn = tm.QPushButton("Create Container...")
        self.new_h5_btn.setToolTip(
            "Primary path: create a fresh technical container for the current workflow"
        )
        self.new_h5_btn.clicked.connect(self.on_new_technical_container)
        actions_top_row.addWidget(self.new_h5_btn)

        self.load_h5_btn = tm.QPushButton("Load Container…")
        self.load_h5_btn.setToolTip(
            "Primary path: load an existing technical HDF5 container and continue from it"
        )
        self.load_h5_btn.clicked.connect(self.load_technical_h5)
        actions_top_row.addWidget(self.load_h5_btn)

        self.load_files_btn = tm.QPushButton("Load Files (Recovery)…")
        self.load_files_btn.setToolTip(
            "Recovery path: rebuild active technical container state from raw technical files"
        )
        self.load_files_btn.clicked.connect(self.load_technical_files)
        actions_top_row.addWidget(self.load_files_btn)

        self.dist_btn = tm.QPushButton("Distances...")
        self.dist_btn.setToolTip("Configure detector distances for technical measurements")
        self.dist_btn.clicked.connect(self.configure_detector_distances)
        actions_top_row.addWidget(self.dist_btn)

        self.update_poni_btn = tm.QPushButton("Update PONI...")
        self.update_poni_btn.setToolTip("Update PONI files for active technical container")
        self.update_poni_btn.clicked.connect(self.update_active_technical_container_poni)
        actions_bottom_row.addWidget(self.update_poni_btn)

        self.auto_poni_btn = tm.QPushButton("Auto PONI")
        self.auto_poni_btn.setToolTip(
            "Fit PONI from AgBh frames at 2 cm (rings 2–5) or 17 cm (rings 1–3); show detectors and I(q)"
        )
        self.auto_poni_btn.clicked.connect(self.run_auto_poni)
        actions_bottom_row.addWidget(self.auto_poni_btn)

        self.lock_h5_btn = tm.QPushButton("Lock Container")
        self.lock_h5_btn.setToolTip("Lock active technical container for production use")
        self.lock_h5_btn.clicked.connect(self.lock_active_technical_container)
        actions_bottom_row.addWidget(self.lock_h5_btn)

        self.archive_h5_btn = tm.QPushButton("Archive Container")
        self.archive_h5_btn.setToolTip(
            "Archive active container (irreversible): lock if needed and move container + related files to archive"
        )
        self.archive_h5_btn.clicked.connect(self.archive_active_technical_container)
        actions_bottom_row.addWidget(self.archive_h5_btn)

        # Ulster: single recovery action — reload the newest technical container.
        self.load_previous_btn = tm.QPushButton("Load Previous")
        self.load_previous_btn.setToolTip(
            "Load the newest technical for the current working distance, and cache "
            "the other distance's PONIs too (searches technical/, dual hold, archive)"
        )
        self.load_previous_btn.clicked.connect(self.load_previous_technical_container)
        actions_top_row.addWidget(self.load_previous_btn)

        actions_top_row.addStretch(1)
        actions_bottom_row.addStretch(1)
        actions_layout.addLayout(actions_top_row)
        actions_layout.addLayout(actions_bottom_row)

        outer.addLayout(actions_layout)

        scroll = tm.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(container)
        self.measDock.setWidget(scroll)

        try:
            self.measDock.setMinimumWidth(300)
        except Exception:
            import logging
            logging.getLogger(__name__).debug(
                "Suppressed exception in panel_mixin.py",
                exc_info=True,
            )

        self.addDockWidget(tm.Qt.BottomDockWidgetArea, self.measDock)

        tm.QTimer.singleShot(0, self._sync_compact_measurement_control_widths)
        self.enable_measurement_controls(False)
        self.hardware_state_changed.connect(self.enable_measurement_controls)
        self.hardware_state_changed.connect(lambda _: self.refresh_aux_table_alias_models())
        self.hardware_state_changed.connect(lambda _: self._initialize_continuous_movement_controller())
        self._apply_ulster_technical_panel()

    def _apply_ulster_technical_panel(self):
        """Ulster: technical dock shows the table + Load Previous only."""
        from pathlib import Path

        # Defaults from setup (hidden spins still drive capture when Scan Disk measures).
        cfg = self.config if isinstance(getattr(self, "config", None), dict) else {}
        seconds_block = cfg.get("technical_measurement_seconds")
        if isinstance(seconds_block, dict) and hasattr(self, "integrationTimeSpin"):
            try:
                # Prefer a common AgBh / default key, else first positive value.
                value = None
                for key in ("AGBH", "agbh", "AgBh", "default", "2", "17"):
                    if key in seconds_block:
                        value = float(seconds_block[key])
                        break
                if value is None:
                    for raw in seconds_block.values():
                        try:
                            value = float(raw)
                        except (TypeError, ValueError):
                            continue
                        if value > 0:
                            break
                if value is not None and value > 0:
                    self.integrationTimeSpin.setValue(value)
            except (TypeError, ValueError):
                pass
        frames = cfg.get("technical_capture_frames", 1)
        try:
            if hasattr(self, "captureFramesSpin"):
                self.captureFramesSpin.setValue(max(1, int(frames)))
        except (TypeError, ValueError):
            pass
        move_on = bool(cfg.get("technical_move_continuous", False))
        if hasattr(self, "moveContinuousCheck"):
            self.moveContinuousCheck.setChecked(move_on)
        radius = cfg.get("technical_move_radius_mm", 2.0)
        try:
            if hasattr(self, "movementRadiusSpin"):
                self.movementRadiusSpin.setValue(float(radius))
        except (TypeError, ValueError):
            pass

        hide = (
            "integrationTimeSpin",
            "captureFramesSpin",
            "moveContinuousCheck",
            "movementRadiusSpin",
            "saveFolderLabel",
            "folderLE",
            "folderBrowseBtn",
            "auxBtn",
            "auxNameLE",
            "_aux_status",
            "new_h5_btn",
            "load_h5_btn",
            "load_files_btn",
            "dist_btn",
            "update_poni_btn",
            "auto_poni_btn",
            "lock_h5_btn",
            "archive_h5_btn",
        )
        for name in hide:
            widget = getattr(self, name, None)
            if widget is not None:
                widget.hide()

        # Hide caption labels that were only locals next to IT / Frames / Radius.
        try:
            root = self.auxTable.parentWidget() if hasattr(self, "auxTable") else None
            if root is not None:
                for child in root.findChildren(_tm().QLabel):
                    text = (child.text() or "").strip()
                    if text in (
                        "Integration Time (s):",
                        "Frames:",
                        "Radius (mm):",
                        "Save Folder:",
                    ):
                        child.hide()
        except Exception:
            pass

        if hasattr(self, "load_previous_btn"):
            self.load_previous_btn.show()
            self.load_previous_btn.setEnabled(True)

    def load_previous_technical_container(self):
        """Load the newest technical for the working distance; also cache the other distance's PONIs.

        Dual Scan Disk parks the non-active distance under technical_dual_hold/. A plain
        "newest file" pick often only finds 17 cm in technical/. This restores both.
        """
        tm = _tm()
        by_distance = self._find_previous_technical_by_distance()
        if not by_distance:
            tm.QMessageBox.information(
                self,
                "Load Previous",
                "No previous technical container was found in storage, dual hold, or archive.",
            )
            if hasattr(self, "_log_technical_event"):
                self._log_technical_event("Load Previous: no technical container found")
            return

        from difra.gui.main_window_ext.technical.distance_settings import nearest_distance

        try:
            prefer = nearest_distance(getattr(self, "working_distance_cm", None))
        except Exception:
            prefer = 2.0
        if prefer not in by_distance:
            prefer = sorted(by_distance, key=lambda cm: by_distance[cm].stat().st_mtime, reverse=True)[0]

        primary_path = by_distance[prefer]
        if hasattr(self, "_log_technical_event"):
            self._log_technical_event(
                "Load Previous: %g cm → %s" % (prefer, primary_path.name)
            )
        ok = self.load_technical_h5_from_path(str(primary_path), show_dialogs=True)
        if not ok:
            return

        if not isinstance(getattr(self, "technical_path_by_distance", None), dict):
            self.technical_path_by_distance = {}
        if not isinstance(getattr(self, "ponis_by_distance", None), dict):
            self.ponis_by_distance = {}

        # Cache active container PONIs under its distance.
        active_ponis = dict(getattr(self, "ponis", None) or {})
        if active_ponis:
            self.ponis_by_distance[float(prefer)] = {
                str(k).upper(): str(v) for k, v in active_ponis.items() if v
            }
        self.technical_path_by_distance[float(prefer)] = primary_path

        extras = []
        for cm, path in sorted(by_distance.items()):
            self.technical_path_by_distance[float(cm)] = path
            if abs(float(cm) - float(prefer)) < 0.5:
                continue
            cached = self._cache_ponis_from_technical(path, float(cm))
            if cached:
                extras.append("%g cm (%s)" % (cm, path.name))
                if hasattr(self, "_log_technical_event"):
                    self._log_technical_event(
                        "Load Previous: also cached %g cm PONIs from %s" % (cm, path.name)
                    )
        self._apply_ponis_for_working_distance(prefer)
        if extras:
            tm.QMessageBox.information(
                self,
                "Load Previous",
                "Active technical: %g cm\n%s\n\nAlso cached PONIs for:\n%s"
                % (prefer, primary_path.name, "\n".join(extras)),
            )

    def _technical_distance_from_path(self, path):
        """Parse 2 / 17 from technical_*_2cm_*.nxs.h5 style names."""
        import re
        from pathlib import Path

        name = Path(path).name.lower()
        match = re.search(r"(?:^|_)(\d+(?:\.\d+)?)cm(?:_|\.|$)", name)
        if not match:
            return None
        try:
            from difra.gui.main_window_ext.technical.distance_settings import nearest_distance

            return float(nearest_distance(float(match.group(1))))
        except Exception:
            return float(match.group(1))

    def _find_previous_technical_container(self):
        """Newest technical overall (compat). Prefer working-distance when both exist."""
        by_distance = self._find_previous_technical_by_distance()
        if not by_distance:
            return None
        try:
            from difra.gui.main_window_ext.technical.distance_settings import nearest_distance

            prefer = nearest_distance(getattr(self, "working_distance_cm", None))
            if prefer in by_distance:
                return by_distance[prefer]
        except Exception:
            pass
        return sorted(
            by_distance.values(),
            key=lambda p: p.stat().st_mtime if p.exists() else 0.0,
            reverse=True,
        )[0]

    def _find_previous_technical_by_distance(self):
        """Newest technical file per working distance (2 cm and 17 cm).

        Searches live technical/, technical_dual_hold/, and archive.
        """
        from pathlib import Path

        from difra.gui.main_window_ext.technical.helpers import (
            _get_technical_archive_folder,
            _get_technical_storage_folder,
        )
        from difra.gui.main_window_ext.technical.technical_startup_reconcile import (
            list_archived_technical_containers,
        )

        cfg = self.config if hasattr(self, "config") else None
        candidates = []
        try:
            storage = Path(_get_technical_storage_folder(cfg))
            if hasattr(self, "_list_storage_technical_containers"):
                candidates.extend(self._list_storage_technical_containers(storage) or [])
            else:
                for pattern in ("technical_*.nxs.h5", "technical_*.h5"):
                    candidates.extend(storage.glob(pattern))
            # Dual Scan Disk parks the other distance here — must be included.
            hold = storage.parent / "technical_dual_hold"
            if hold.is_dir():
                for pattern in ("technical_*.nxs.h5", "technical_*.h5"):
                    candidates.extend(hold.glob(pattern))
        except Exception:
            pass
        try:
            candidates.extend(list_archived_technical_containers(self) or [])
        except Exception:
            try:
                archive = Path(_get_technical_archive_folder(cfg))
                for pattern in ("technical_*.nxs.h5", "technical_*.h5"):
                    candidates.extend(archive.rglob(pattern))
            except Exception:
                pass

        best = {}
        seen = set()
        for item in candidates:
            path = Path(item)
            if not path.is_file():
                continue
            try:
                key = str(path.resolve())
            except (OSError, RuntimeError):
                key = str(path)
            if key in seen:
                continue
            seen.add(key)
            cm = self._technical_distance_from_path(path)
            if cm is None:
                continue
            prev = best.get(cm)
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            if prev is None or mtime >= prev[0]:
                best[cm] = (mtime, path)
        return {cm: pair[1] for cm, pair in best.items()}

    def _cache_ponis_from_technical(self, path, distance_cm):
        """Read PRIMARY/SECONDARY PONI text from a technical file into ponis_by_distance."""
        import h5py
        from pathlib import Path

        path = Path(path)
        if not path.is_file():
            return False
        loaded = {}
        try:
            with h5py.File(str(path), "r") as handle:
                poni_group = handle.get("/entry/technical/poni")
                if poni_group is None:
                    return False
                for ds_name in poni_group.keys():
                    ds = poni_group[ds_name]
                    alias = ds.attrs.get("detector_alias", "")
                    if isinstance(alias, bytes):
                        alias = alias.decode("utf-8", "replace")
                    alias = str(alias or "").strip().upper()
                    if alias not in ("PRIMARY", "SECONDARY"):
                        # Fall back to dataset name hints.
                        upper = str(ds_name).upper()
                        if "PRIMARY" in upper:
                            alias = "PRIMARY"
                        elif "SECONDARY" in upper:
                            alias = "SECONDARY"
                        else:
                            continue
                    blob = ds[()]
                    if isinstance(blob, bytes):
                        text = blob.decode("utf-8", "replace")
                    else:
                        text = str(blob)
                    if text.strip():
                        loaded[alias] = text
        except Exception:
            return False
        if not loaded:
            return False
        if not isinstance(getattr(self, "ponis_by_distance", None), dict):
            self.ponis_by_distance = {}
        self.ponis_by_distance[float(distance_cm)] = loaded
        return True

    def _apply_ponis_for_working_distance(self, distance_cm=None):
        """Put the last-used PONIs for this working distance into owner.ponis.

        Prefers the in-session cache (updated when leaving 2/17 cm or after Auto PONI).
        Falls back to the last Accept PONI saved on disk for that distance.
        """
        from difra.gui.main_window_ext.technical.distance_settings import nearest_distance

        try:
            cm = nearest_distance(
                distance_cm if distance_cm is not None else getattr(self, "working_distance_cm", None)
            )
        except Exception:
            return False
        by_dist = getattr(self, "ponis_by_distance", None) or {}
        block = by_dist.get(float(cm))
        if not block:
            # Allow soft key match (2 vs 2.0).
            for key, value in by_dist.items():
                try:
                    if abs(float(key) - float(cm)) < 0.5:
                        block = value
                        break
                except (TypeError, ValueError):
                    continue
        if not block:
            try:
                from difra.gui.main_window_ext.technical.agbh_20mm_poni import accepted_ponis_for

                accepted = accepted_ponis_for(cm)
            except Exception:
                logger.debug("Accepted PONI lookup skipped", exc_info=True)
                accepted = None
            if accepted:
                block = accepted
                if not isinstance(getattr(self, "ponis_by_distance", None), dict):
                    self.ponis_by_distance = {}
                self.ponis_by_distance[float(cm)] = dict(accepted)
        if not block:
            return False
        if not isinstance(getattr(self, "ponis", None), dict):
            self.ponis = {}
        if not isinstance(getattr(self, "poni_files", None), dict):
            self.poni_files = {}
        for alias in ("PRIMARY", "SECONDARY"):
            text = block.get(alias) or block.get(alias.lower())
            if not (isinstance(text, str) and text.strip()):
                continue
            self.ponis[alias] = text
            self.poni_files[alias] = {
                "path": "",
                "name": "%gcm_%s.poni" % (cm, alias),
            }
        return True

    def _sync_compact_measurement_control_widths(self):
        """Align compact input rows (no-op layout after Ulster slim; keep dock usable)."""
        try:
            if hasattr(self, "load_previous_btn") and self.load_previous_btn.isVisible():
                dock_width = max(280, self.load_previous_btn.sizeHint().width() + 40)
            else:
                dock_width = 300
            self.resizeDocks([self.measDock], [dock_width], _tm().Qt.Horizontal)
        except Exception:
            import logging
            logging.getLogger(__name__).debug(
                "Suppressed exception in panel_mixin.py",
                exc_info=True,
            )

    def enable_measurement_controls(self, enable: bool):
        status = "enabled" if enable else "disabled"
        self._log_technical_event(f"Technical measurement controls {status}")
        widgets = [
            self.integrationTimeSpin,
            self.captureFramesSpin,
            self.moveContinuousCheck,
            self.movementRadiusSpin,
            self.folderLE,
            self.auxNameLE,
        ]
        if hasattr(self, "load_h5_btn"):
            self.load_h5_btn.setEnabled(True)
        if hasattr(self, "load_files_btn"):
            self.load_files_btn.setEnabled(True)
        if hasattr(self, "new_h5_btn"):
            self.new_h5_btn.setEnabled(True)
        if hasattr(self, "lock_h5_btn"):
            self.lock_h5_btn.setEnabled(True)
        if hasattr(self, "archive_h5_btn"):
            self.archive_h5_btn.setEnabled(True)
        if hasattr(self, "update_poni_btn"):
            self.update_poni_btn.setEnabled(True)
        if hasattr(self, "load_previous_btn"):
            self.load_previous_btn.setEnabled(True)

        for w in widgets:
            w.setEnabled(enable)

        if hasattr(self, "auxTable"):
            # Viewing and reopening already-loaded technical data should stay
            # available even when capture hardware is offline.
            self.auxTable.setEnabled(True)

        self._update_distance_dependent_controls()

    def _update_distance_dependent_controls(self):
        has_distances = hasattr(self, "_detector_distances") and bool(self._detector_distances)

        if hasattr(self, "auxBtn"):
            self.auxBtn.setEnabled(has_distances)
        if hasattr(self, "pyfai_btn"):
            self.pyfai_btn.setEnabled(has_distances)
        if hasattr(self, "update_poni_btn"):
            self.update_poni_btn.setEnabled(has_distances)
        if hasattr(self, "auto_poni_btn"):
            self.auto_poni_btn.setEnabled(has_distances)
        if hasattr(self, "lock_h5_btn"):
            self.lock_h5_btn.setEnabled(has_distances)

        if not has_distances and hasattr(self, "auxBtn"):
            self.auxBtn.setStyleSheet("color: gray;")
        elif hasattr(self, "auxBtn"):
            self.auxBtn.setStyleSheet("")

    def _update_window_title_with_distances(self):
        if not hasattr(self, "_detector_distances") or not self._detector_distances:
            return

        detector_configs = self.config.get("detectors", [])
        distance_parts = []
        for detector_id, distance_cm in sorted(self._detector_distances.items()):
            detector_config = next((d for d in detector_configs if d.get("id") == detector_id), None)
            alias = detector_config.get("alias", detector_id) if detector_config else detector_id
            distance_parts.append(f"{alias}: {distance_cm} cm")

        distance_str = ", ".join(distance_parts)
        base_title = "EosDX Scanning Software"
        try:
            from difra.gui.main_window_ext.technical.operator_mode import operator_mode
            if operator_mode():
                base_title = "EosDX Scanning Software — Operator"
        except Exception:
            pass
        is_dev = self.config.get("DEV", False)
        dev_suffix = " [DEMO]" if is_dev else ""

        new_title = f"{base_title} ({distance_str}){dev_suffix}"
        self.setWindowTitle(new_title)
        self._log_technical_event(f"Window title updated with distances: {distance_str}")

    def configure_detector_distances(self):
        tm = _tm()
        from difra.gui.detector_distance_config_dialog import DetectorDistanceConfigDialog

        detector_configs = self.config.get("detectors", [])
        if not detector_configs:
            tm.QMessageBox.warning(
                self,
                "No Detectors",
                "No detector configuration found.",
            )
            return

        active_detector_ids = self._get_active_detector_ids()
        active_detector_configs = [d for d in detector_configs if d.get("id") in active_detector_ids]
        if not active_detector_configs:
            tm.QMessageBox.warning(
                self,
                "No Active Detectors",
                "No active detectors configured.",
            )
            return

        current_distances = getattr(self, "_detector_distances", {})
        dialog = DetectorDistanceConfigDialog(
            detector_configs=active_detector_configs,
            current_distances=current_distances,
            parent=self,
        )

        if dialog.exec_() == tm.QDialog.Accepted:
            previous_distances = getattr(self, "_detector_distances", {})
            distances = dialog.get_distances()
            self._detector_distances = distances

            dist_str = ", ".join(
                f"{d.get('alias', d['id'])}: {distances.get(d['id'], 'N/A')} cm"
                for d in active_detector_configs
            )
            if hasattr(self, "_on_detector_distances_updated"):
                try:
                    setattr(self, "_skip_distance_prompt_once", True)
                    self._on_detector_distances_updated()
                except Exception as exc:
                    self._detector_distances = previous_distances
                    logger.warning("Distance update hook failed: %s", exc, exc_info=True)
                    return
                finally:
                    setattr(self, "_skip_distance_prompt_once", False)

            self._log_technical_event(f"Configured distances: {dist_str}")
            self._update_window_title_with_distances()
            self._update_distance_dependent_controls()

            tm.QMessageBox.information(
                self,
                "Distances Configured",
                f"Detector distances set:\n\n{dist_str}",
            )

    def _initialize_continuous_movement_controller(self):
        try:
            from difra.gui.technical.continuous_movement import ContinuousMovementController

            stage_controller = None
            if hasattr(self, "hardware_controller") and self.hardware_controller:
                stage_controller = self.hardware_controller.stage_controller
            elif getattr(self, "stage_controller", None) is not None:
                stage_controller = self.stage_controller
            elif hasattr(self, "hardware_client") and self.hardware_client:
                stage_controller = self.hardware_client.stage_controller

            if stage_controller:
                self.continuous_movement_controller = ContinuousMovementController(
                    stage_controller=stage_controller, parent=self
                )
                self.continuous_movement_controller.movement_error.connect(
                    lambda msg: self._log_technical_event(f"Movement error: {msg}")
                )
                self._log_technical_event("Continuous movement controller initialized")
                logger.info("Continuous movement controller initialized")
            else:
                self._log_technical_event("No stage controller available for continuous movement")
                logger.debug("No stage controller available for continuous movement")
        except ImportError as e:
            logger.warning(f"Failed to import continuous movement controller: {e}")
        except Exception as e:
            logger.error(f"Error initializing continuous movement controller: {e}", exc_info=True)

    def _browse_folder(self):
        tm = _tm()
        if self._is_technical_output_folder_locked():
            locked_folder = self._current_technical_output_folder()
            tm.QMessageBox.information(
                self,
                "Technical Folder Locked",
                "Technical output folder is locked to the active technical container.\n\n"
                f"Folder: {locked_folder}",
            )
            self._refresh_technical_output_folder_lock()
            return
        f = tm.QFileDialog.getExistingDirectory(self, "Select Folder")
        if f:
            self.folderLE.setText(f)
            self._on_technical_folder_changed()

    def _current_technical_output_folder(self) -> str:
        active_path = None
        if hasattr(self, "_active_technical_container_path_obj"):
            try:
                active_path = self._active_technical_container_path_obj()
            except Exception:
                active_path = None
        if active_path is not None and active_path.exists():
            return str(active_path.parent)

        locked = str(getattr(self, "_technical_output_folder_locked_path", "") or "").strip()
        if locked:
            return locked
        return str((self.folderLE.text() or "").strip())

    def _is_technical_output_folder_locked(self) -> bool:
        active_path = None
        if hasattr(self, "_active_technical_container_path_obj"):
            try:
                active_path = self._active_technical_container_path_obj()
            except Exception:
                active_path = None
        return bool(active_path is not None and active_path.exists())

    def _refresh_technical_output_folder_lock(self):
        locked_folder = ""
        active_path = None
        if hasattr(self, "_active_technical_container_path_obj"):
            try:
                active_path = self._active_technical_container_path_obj()
            except Exception:
                active_path = None

        if active_path is not None and active_path.exists():
            locked_folder = str(active_path.parent)

        self._technical_output_folder_locked_path = locked_folder

        if hasattr(self, "folderLE") and self.folderLE is not None:
            if locked_folder:
                self.folderLE.setText(locked_folder)
            try:
                self.folderLE.setReadOnly(bool(locked_folder))
            except Exception:
                import logging
                logging.getLogger(__name__).debug(
                    "Suppressed exception in panel_mixin.py",
                    exc_info=True,
                )
            try:
                self.folderLE.setToolTip(
                    "Locked to the active technical container folder."
                    if locked_folder
                    else "Technical output folder for technical files and container work."
                )
            except Exception:
                import logging
                logging.getLogger(__name__).debug(
                    "Suppressed exception in panel_mixin.py",
                    exc_info=True,
                )

        if hasattr(self, "folderBrowseBtn") and self.folderBrowseBtn is not None:
            self.folderBrowseBtn.setEnabled(not bool(locked_folder))
            try:
                self.folderBrowseBtn.setToolTip(
                    "Cannot change folder while an active technical container exists."
                    if locked_folder
                    else "Browse for technical output folder."
                )
            except Exception:
                import logging
                logging.getLogger(__name__).debug(
                    "Suppressed exception in panel_mixin.py",
                    exc_info=True,
                )

    def _on_technical_folder_changed(self):
        if not hasattr(self, "folderLE") or self.folderLE is None:
            return

        if self._is_technical_output_folder_locked():
            self._refresh_technical_output_folder_lock()
            return

        folder = str((self.folderLE.text() or "").strip())
        if not folder:
            return

        try:
            folder_path = Path(folder)
            folder_path.mkdir(parents=True, exist_ok=True)
            self.folderLE.setText(str(folder_path))
            self._technical_output_folder_locked_path = ""
        except Exception as exc:
            logger.warning("Failed to update technical folder %s: %s", folder, exc)

    def initialize_hardware(self):
        pass
