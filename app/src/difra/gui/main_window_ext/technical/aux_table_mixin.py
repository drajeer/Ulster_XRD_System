import logging
import ntpath
import os
import re
from pathlib import Path

from difra.gui.main_window_ext.technical.aux_table_recovery_mixin import (
    TechnicalAuxTableRecoveryMixin,
)
from difra.gui.main_window_ext.technical.aux_table_state_mixin import (
    TechnicalAuxTableStateMixin,
)


def _tm():
    from difra.gui.main_window_ext import technical_measurements as tm

    return tm


logger = logging.getLogger(__name__)


class TechnicalAuxTableMixin(TechnicalAuxTableRecoveryMixin, TechnicalAuxTableStateMixin):
    @staticmethod
    def _aux_metadata_role():
        tm = _tm()
        return tm.Qt.UserRole + 1

    @staticmethod
    def _aux_source_info_role():
        tm = _tm()
        return tm.Qt.UserRole + 2

    def _extract_capture_metadata_from_path(self, file_path: str):
        metadata = {}
        if not file_path:
            return metadata

        stem = Path(str(file_path)).stem

        integration_match = re.search(
            r"(?:^|_)(\d+(?:\.\d+)?)s(?:_|$)",
            stem,
            flags=re.IGNORECASE,
        )
        if integration_match:
            try:
                metadata["integration_time_ms"] = float(integration_match.group(1)) * 1000.0
            except (TypeError, ValueError):
                logger.debug(
                    "Suppressed exception in aux_table_mixin.py",
                    exc_info=True,
                )

        frames_match = re.search(r"(?:^|_)(\d+)frames(?:_|$)", stem, flags=re.IGNORECASE)
        if frames_match:
            try:
                metadata["n_frames"] = int(frames_match.group(1))
            except (TypeError, ValueError):
                logger.debug(
                    "Suppressed exception in aux_table_mixin.py",
                    exc_info=True,
                )

        thickness_match = re.search(
            r"(?:^|_)(\d+(?:\.\d+)?)mm(?:_|$)",
            stem,
            flags=re.IGNORECASE,
        )
        if thickness_match:
            try:
                metadata["thickness"] = float(thickness_match.group(1))
            except (TypeError, ValueError):
                logger.debug(
                    "Suppressed exception in aux_table_mixin.py",
                    exc_info=True,
                )

        return metadata

    def _get_aux_row_metadata(
        self,
        row: int,
        fallback_path: str = "",
        include_filename_fallback: bool = True,
    ):
        tm = _tm()
        metadata = {}
        file_path = fallback_path

        try:
            file_item = self.auxTable.item(row, self.AUX_COL_FILE)
            if file_item is not None:
                if not file_path:
                    file_path = file_item.data(tm.Qt.UserRole) or ""
                stored = file_item.data(self._aux_metadata_role())
                if isinstance(stored, dict):
                    metadata.update(stored)
        except (AttributeError, RuntimeError, TypeError):
            logger.debug(
                "Suppressed exception in aux_table_mixin.py",
                exc_info=True,
            )

        if include_filename_fallback:
            parsed = self._extract_capture_metadata_from_path(str(file_path or ""))
            for key, value in parsed.items():
                metadata.setdefault(key, value)

        return metadata

    def _add_aux_item_to_list(
        self,
        alias,
        npy_path,
        *,
        source_kind: str = "file",
        source_container: str = "",
        source_dataset: str = "",
        technical_type: str = None,
        is_primary: bool = False,
        source_row_id: str = "",
        explicit_metadata: dict = None,
    ):
        tm = _tm()

        try:
            if (
                source_kind == "file"
                and not getattr(self, "_restoring_aux_table", False)
                and not self._validate_timestamp_before_alias(npy_path)
            ):
                tm.QMessageBox.warning(
                    self,
                    "Filename format",
                    "File name should include timestamp before detector alias\n"
                    "Expected pattern like: name_YYYYMMDD_HHMMSS_..._ALIAS.ext",
                )
        except (AttributeError, RuntimeError, TypeError):
            logger.debug(
                "Suppressed exception in aux_table_mixin.py",
                exc_info=True,
            )

        row = self.auxTable.rowCount()
        self.auxTable.insertRow(row)

        primary_checkbox = tm.QCheckBox()
        primary_checkbox.setChecked(bool(is_primary))
        primary_checkbox.setToolTip("Mark as primary measurement (unchecked = supplementary)")
        primary_checkbox.stateChanged.connect(self._on_aux_row_updated)
        checkbox_widget = tm.QWidget()
        checkbox_layout = tm.QHBoxLayout(checkbox_widget)
        checkbox_layout.addWidget(primary_checkbox)
        checkbox_layout.setAlignment(tm.Qt.AlignCenter)
        checkbox_layout.setContentsMargins(0, 0, 0, 0)
        self.auxTable.setCellWidget(row, 0, checkbox_widget)

        source_ref = str(npy_path or "")
        if source_kind == "container" and source_container and source_dataset:
            source_ref = f"h5ref://{source_container}#{source_dataset}"

        raw_path = str(npy_path or "")
        display_name = ""
        if source_kind == "container":
            display_name = (
                ntpath.basename(raw_path)
                or Path(str(source_dataset or "")).parent.name
                or str(source_row_id or "").strip()
                or "from_container"
            )
        else:
            display_name = (
                Path(raw_path).name
                or ntpath.basename(raw_path)
                or str(source_row_id or "").strip()
                or "from_file"
            )
        display = f"{alias}: {display_name}"
        file_item = tm.QTableWidgetItem(display)
        file_item.setFlags(tm.Qt.ItemIsSelectable | tm.Qt.ItemIsEnabled)
        file_item.setData(tm.Qt.UserRole, source_ref)
        metadata = self._extract_capture_metadata_from_path(str(npy_path))
        pending_metadata = getattr(self, "_pending_aux_capture_metadata", None)
        if isinstance(pending_metadata, dict):
            for key, value in pending_metadata.items():
                if value is not None:
                    metadata[key] = value
        if isinstance(explicit_metadata, dict):
            for key, value in explicit_metadata.items():
                if value is not None:
                    metadata[key] = value
        if metadata:
            file_item.setData(self._aux_metadata_role(), metadata)
        file_item.setData(
            self._aux_source_info_role(),
            {
                "source_kind": str(source_kind or "file"),
                "source_path": str(npy_path or ""),
                "container_path": str(source_container or ""),
                "dataset_path": str(source_dataset or ""),
                "row_id": str(source_row_id or ""),
            },
        )
        self.auxTable.setItem(row, 1, file_item)

        type_cb = self._make_type_combobox()
        self.auxTable.setCellWidget(row, 2, type_cb)

        alias_cb = self._make_alias_combobox(preselect=alias)
        self.auxTable.setCellWidget(row, 3, alias_cb)
        if hasattr(alias_cb, "currentTextChanged"):
            alias_cb.currentTextChanged.connect(self._on_aux_row_updated)

        if technical_type:
            idx = type_cb.findText(technical_type) if hasattr(type_cb, "findText") else -1
            if idx >= 0:
                type_cb.setCurrentIndex(idx)

        try:
            inferred_type = (
                technical_type
                if technical_type
                else self._infer_type_from_filename(str(npy_path or ""))
            )
            if inferred_type:
                type_cb = self.auxTable.cellWidget(row, 2)
                if type_cb and hasattr(type_cb, "findText"):
                        idx = type_cb.findText(inferred_type)
                        if idx >= 0:
                            type_cb.setCurrentIndex(idx)
                            self._log_technical_event(
                                f"Added {inferred_type} measurement: {alias} "
                                f"({os.path.basename(str(npy_path or ''))})"
                            )
        except (AttributeError, RuntimeError, TypeError, ValueError):
            logger.debug(
                "Suppressed exception in aux_table_mixin.py",
                exc_info=True,
            )

        self._on_aux_row_updated()

    def _file_base(self, typ: str) -> str:
        le = getattr(self, f"{str(typ or '').lower()}NameLE", None)
        txt = ""
        if le is not None and hasattr(le, "text"):
            txt = le.text().strip().replace(" ", "_")
        return txt or str(typ or "capture").strip().lower() or "capture"

    def _validate_timestamp_before_alias(self, file_path: str) -> bool:
        base = os.path.basename(file_path)
        name, _ext = os.path.splitext(base)
        toks = name.split("_")
        if len(toks) < 3:
            return False
        stamp_match = re.search(r"\d{8}_\d{6}", name)
        if not stamp_match:
            return False
        alias = toks[-1]
        if not re.fullmatch(r"[A-Za-z0-9]+", alias):
            return False
        return stamp_match.start() < (len(name) - len(alias))

    def _infer_alias_from_filename(self, file_path: str) -> str:
        base = os.path.basename(file_path)
        alias = os.path.splitext(base)[0].split("_")[-1]
        try:
            active_aliases = self._get_active_detector_aliases()
            if alias in active_aliases:
                return alias
        except (AttributeError, TypeError):
            logger.debug(
                "Suppressed exception in aux_table_mixin.py",
                exc_info=True,
            )
        return alias

    def _infer_type_from_filename(self, file_path: str) -> str:
        base = os.path.basename(file_path).lower()
        for type_option in self.TYPE_OPTIONS:
            if type_option.lower() in base:
                return type_option
        if "background" in base:
            return "BACKGROUND"
        if "dark" in base:
            return "DARK"
        if "empty" in base:
            return "EMPTY"
        if "agbh" in base:
            return "AGBH"
        return None

    def _get_active_detector_aliases(self):
        dev_mode = self.config.get("DEV", False)
        ids = self.config.get("dev_active_detectors", []) if dev_mode else self.config.get("active_detectors", [])
        return [d.get("alias") for d in self.config.get("detectors", []) if d.get("id") in ids]

    def _get_active_detector_ids(self):
        dev_mode = self.config.get("DEV", False)
        return self.config.get("dev_active_detectors", []) if dev_mode else self.config.get("active_detectors", [])

    def _normalize_technical_type(self, typ: str) -> str:
        if typ == "SPECIAL":
            return "WATER"
        return typ

    def _make_type_combobox(self):
        tm = _tm()
        cb = tm.QComboBox()
        try:
            from PyQt5.QtWidgets import QComboBox as _QtComboBox, QWidget as _QtWidget

            if not isinstance(cb, _QtWidget):
                cb = _QtComboBox()
        except (ImportError, AttributeError, TypeError):
            logger.debug(
                "Suppressed exception in aux_table_mixin.py",
                exc_info=True,
            )
        if hasattr(cb, "addItem"):
            cb.addItem(self.NO_SELECTION_LABEL, None)
            for t in self.TYPE_OPTIONS:
                cb.addItem(t, t)
        if hasattr(cb, "currentTextChanged"):
            cb.currentTextChanged.connect(self._on_type_changed)
        return cb

    def _on_type_changed(self, new_type):
        tm = _tm()
        sender = self.sender()
        if not isinstance(sender, tm.QComboBox):
            return

        trigger_row = None
        for row in range(self.auxTable.rowCount()):
            if self.auxTable.cellWidget(row, 2) is sender:
                trigger_row = row
                break
        if trigger_row is None:
            return

        if new_type == self.NO_SELECTION_LABEL:
            self._on_aux_row_updated()
            return

        file_item = self.auxTable.item(trigger_row, 1)
        if not file_item:
            self._on_aux_row_updated()
            return

        file_path = file_item.data(tm.Qt.UserRole)
        if not file_path:
            self._on_aux_row_updated()
            return

        # Auto-sync type across detector aliases for the same captured file only for
        # regular file-backed rows. Container-backed rows use explicit row identity.
        if str(file_path).startswith("h5ref://"):
            self._on_aux_row_updated()
            return

        base_name = Path(file_path).stem
        parts = base_name.split("_")
        if len(parts) < 2:
            self._on_aux_row_updated()
            return
        measurement_name = "_".join(parts[:-1])

        for row in range(self.auxTable.rowCount()):
            if row == trigger_row:
                continue
            row_file_item = self.auxTable.item(row, 1)
            if not row_file_item:
                continue
            row_file_path = row_file_item.data(tm.Qt.UserRole)
            if not row_file_path:
                continue

            row_base_name = Path(row_file_path).stem
            row_parts = row_base_name.split("_")
            if len(row_parts) < 2:
                continue

            row_measurement_name = "_".join(row_parts[:-1])
            if row_measurement_name == measurement_name:
                type_cb = self.auxTable.cellWidget(row, 2)
                if isinstance(type_cb, tm.QComboBox):
                    type_cb.blockSignals(True)
                    type_cb.setCurrentText(new_type)
                    type_cb.blockSignals(False)
                    self._log_technical_event(f"Auto-synced type to {new_type} for row {row + 1}")
        self._on_aux_row_updated()

    def _make_alias_combobox(self, preselect=None):
        tm = _tm()
        cb = tm.QComboBox()
        try:
            from PyQt5.QtWidgets import QComboBox as _QtComboBox, QWidget as _QtWidget

            if not isinstance(cb, _QtWidget):
                cb = _QtComboBox()
        except (ImportError, AttributeError, TypeError):
            logger.debug(
                "Suppressed exception in aux_table_mixin.py",
                exc_info=True,
            )
        if hasattr(cb, "addItem"):
            cb.addItem(self.NO_SELECTION_LABEL, None)
            aliases = list(self._get_active_detector_aliases())
            preselect_alias = str(preselect or "").strip()
            if preselect_alias and preselect_alias not in aliases:
                aliases.append(preselect_alias)
            for alias in aliases:
                cb.addItem(alias, alias)
        if preselect:
            if hasattr(cb, "findText") and hasattr(cb, "setCurrentIndex"):
                idx = cb.findText(preselect)
                if idx >= 0:
                    cb.setCurrentIndex(idx)
        if hasattr(cb, "currentTextChanged"):
            cb.currentTextChanged.connect(self._on_aux_row_updated)
        return cb

    def _on_aux_row_updated(self, *_args):
        """Notify container workflow that table state changed."""
        if getattr(self, "_restoring_aux_table", False):
            return
        if getattr(self, "_loading_technical_container", False):
            return
        sync_fn = getattr(self, "_sync_active_technical_container_from_table", None)
        if callable(sync_fn):
            try:
                sync_fn()
            except (AttributeError, RuntimeError, TypeError, ValueError):
                logger.debug(
                    "Suppressed exception in aux_table_mixin.py",
                    exc_info=True,
                )

    def refresh_aux_table_alias_models(self):
        aliases = self._get_active_detector_aliases()
        for row in range(self.auxTable.rowCount()):
            cb = self.auxTable.cellWidget(row, 3)
            if not hasattr(cb, "addItem"):
                continue
            current = cb.currentText()
            cb.blockSignals(True)
            cb.clear()
            cb.addItem(self.NO_SELECTION_LABEL, None)
            for a in aliases:
                cb.addItem(a, a)
            if current and current in aliases:
                cb.setCurrentText(current)
            cb.blockSignals(False)
