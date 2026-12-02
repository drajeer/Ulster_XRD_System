"""Browse every saved session under the XENA_2 data folder, filtered by study.

Opens the Disk Viewer on the disk that session belongs to. Nothing is changed
and no hardware is moved.

Launch with Xena_Data_Viewer.bat.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

# Before HDF5 loads. This program only reads. The lock it used to take stopped
# Scan Disk from opening the same session file (Win32 error 33).
os.environ["HDF5_USE_FILE_LOCKING"] = "FALSE"

INSTALL_ROOT = Path(__file__).resolve().parent
SRC_ROOT = INSTALL_ROOT / "app" / "src"
RUNTIME_PACKAGES = INSTALL_ROOT / "runtime-packages"
DATA_ROOT = Path(r"C:\Users\Public\Documents\Diffra\Ulster_Copper_2")
DIFFRA_PYTHON = Path(
    r"C:\ProgramData\Diffra\Miniforge3\envs\Ulster_Copper_2\python.exe"
)


def _relaunch_with_diffra_python() -> None:
    if not DIFFRA_PYTHON.exists():
        return
    try:
        current = Path(sys.executable).resolve()
        target = DIFFRA_PYTHON.resolve()
    except OSError:
        current = Path(sys.executable)
        target = DIFFRA_PYTHON
    if current == target:
        return
    import subprocess

    env = os.environ.copy()
    prefix = os.pathsep.join(
        str(path) for path in (RUNTIME_PACKAGES, SRC_ROOT) if path.exists()
    )
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = prefix + (os.pathsep + existing if existing else "")
    env["PYTHONNOUSERSITE"] = "1"
    lib_bin = DIFFRA_PYTHON.parent / "Library" / "bin"
    if lib_bin.exists():
        env["PATH"] = str(lib_bin) + os.pathsep + env.get("PATH", "")
    raise SystemExit(
        subprocess.call(
            [str(DIFFRA_PYTHON), "-u", str(Path(__file__).resolve()), *sys.argv[1:]],
            env=env,
        )
    )


_relaunch_with_diffra_python()

for _path in (RUNTIME_PACKAGES, SRC_ROOT):
    text = str(_path)
    if _path.exists() and text not in sys.path:
        sys.path.insert(0, text)

if sys.platform == "win32":
    conda_lib_bin = Path(sys.executable).parent / "Library" / "bin"
    if conda_lib_bin.exists():
        os.environ["PATH"] = str(conda_lib_bin) + os.pathsep + os.environ.get("PATH", "")
        try:
            import ctypes

            ctypes.windll.kernel32.SetDllDirectoryW(str(conda_lib_bin))
        except Exception:
            pass

import json

import shutil

from difra.gui.main_window_ext.technical.disk_index import (
    distances_in_index,
    find_session,
    load_index,
    save_index,
)
from difra.gui.main_window_ext.technical.disk_viewer import DiskViewerWindow
from difra.gui.qt_compat import (
    QApplication,
    QBrush,
    QColor,
    QComboBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
    Qt,
)

DELETE_PASSWORD = "delete"


def _read_json(path: Path) -> dict:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


def _text(value) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    if value is None:
        return ""
    return str(value).strip()


def resolve_data_root() -> Path:
    """The scan folder Diffra is set to use on this PC."""
    config_dir = SRC_ROOT / "difra" / "resources" / "config"
    for name in ("main_win.json", "main.json", "global.json"):
        folder = _read_json(config_dir / name).get("difra_base_folder")
        if folder and Path(str(folder)).is_dir():
            return Path(str(folder))
    if DATA_ROOT.is_dir():
        return DATA_ROOT
    return DATA_ROOT


def _session_attrs(path: Path) -> dict:
    import h5py

    keys = (
        "study_name",
        "specimenId",
        "sample_id",
        "distance_cm",
        "acquisition_date",
        "operator_id",
    )
    with h5py.File(str(path), "r", locking=False) as handle:
        return {key: _text(handle.attrs.get(key)) for key in keys}


def _sample_groups(index: dict):
    groups = []
    by_distance = index.get("by_distance_cm")
    if isinstance(by_distance, dict) and by_distance:
        for block in by_distance.values():
            if isinstance(block, dict):
                groups.append(block.get("samples") or {})
    if not groups:
        groups.append(index.get("samples") or {})
    return groups


def _blank(value, fallback=""):
    text = str(value or "").strip()
    return text or fallback


class _Owner:
    def __init__(self, config):
        self.config = config


class DataViewer(DiskViewerWindow):
    """Map, frame and I(q), with the session table in place of the disk."""

    COL_SAMPLE = 0
    COL_DISK = 1
    COL_DATE = 2
    COL_2CM = 3
    COL_17CM = 4
    DISTANCE_COLUMNS = {3: 2.0, 4: 17.0}

    def __init__(self, data_root: Path):
        self.data_root = data_root
        self.rows = []
        self._shown_key = None
        self._updating_table = False
        owner = _Owner({"difra_base_folder": str(data_root)})
        super().__init__(owner)
        self.setWindowTitle("Data Viewer")
        self.resize(1680, 920)
        self.investigate_btn.hide()
        self.open_disk_btn.hide()
        self.disk.hide()
        self.title.hide()
        self._set_distance_toggle_visible(False)
        if hasattr(self, "agbh_t_label"):
            self.agbh_t_label.hide()
        if hasattr(self, "agbh_t"):
            self.agbh_t.hide()
        self.left_panel.setFixedWidth(520)
        if self.view_distance_cm is None:
            self.view_distance_cm = 2.0
        self._install_table()
        self.reload(select_newest=True)

    def _install_table(self) -> None:
        picker = QWidget()
        picker_layout = QVBoxLayout(picker)
        picker_layout.setContentsMargins(0, 0, 0, 0)
        bar = QHBoxLayout()
        bar.addWidget(QLabel("Study"))
        self.study_combo = QComboBox()
        # Do not pass the combo index into _apply_filter (that crashed All studies / TEST_ASH).
        self.study_combo.currentIndexChanged.connect(lambda _index: self._apply_filter())
        bar.addWidget(self.study_combo, 1)
        refresh = QPushButton("Refresh")
        refresh.clicked.connect(lambda: self.reload(select_newest=False))
        bar.addWidget(refresh)
        picker_layout.addLayout(bar)

        delete_bar = QHBoxLayout()
        self.delete_scan_btn = QPushButton("Delete scan…")
        self.delete_scan_btn.setToolTip("Delete the selected sample's session files from this computer")
        self.delete_scan_btn.clicked.connect(self._delete_selected_scan)
        delete_bar.addWidget(self.delete_scan_btn)
        self.delete_study_btn = QPushButton("Delete study…")
        self.delete_study_btn.setToolTip("Delete every sample in the selected study from this computer")
        self.delete_study_btn.clicked.connect(self._delete_selected_study)
        delete_bar.addWidget(self.delete_study_btn)
        delete_bar.addStretch(1)
        picker_layout.addLayout(delete_bar)

        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["Sample", "Disk", "Date", "2 cm", "17 cm"])
        self.table.setSelectionBehavior(self.table.SelectRows)
        self.table.setSelectionMode(self.table.SingleSelection)
        self.table.setEditTriggers(self.table.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.cellClicked.connect(self._on_cell_clicked)
        self.table.itemSelectionChanged.connect(self._paint_distance_cells)
        self.table.horizontalHeader().setStretchLastSection(False)
        self.table.setStyleSheet(
            "QTableWidget::item:selected {"
            "  background: #0b57d0;"
            "  color: #ffffff;"
            "  font-weight: bold;"
            "}"
            "QTableWidget::item:selected:!active {"
            "  background: #0b57d0;"
            "  color: #ffffff;"
            "}"
        )
        picker_layout.addWidget(self.table, 1)
        self.showing_label = QLabel("Nothing selected")
        self.showing_label.setWordWrap(True)
        self.showing_label.setStyleSheet(
            "font-size: 14px; font-weight: bold; color: #ffffff;"
            " background: #0b57d0; padding: 8px; border-radius: 4px;"
        )
        picker_layout.addWidget(self.showing_label)
        self.session_count = QLabel("")
        picker_layout.addWidget(self.session_count)
        # Keep the list banner in sync when Combine SAXS/WAXS is toggled.
        if getattr(self, "saxs_waxs", None) is not None:
            self.saxs_waxs.clicked.connect(self._on_saxs_waxs_clicked)
        self.left_layout.insertWidget(0, picker, 1)
        info_index = self.left_layout.indexOf(self.info)
        if info_index >= 0:
            self.left_layout.setStretch(info_index, 0)

    def reload(self, select_newest: bool = False) -> None:
        self.rows = collect_rows(self.data_root, self.owner.config)
        newest = self.rows[0]["study"] if self.rows else ""
        ordered = []
        for row in self.rows:
            if row["study"] not in ordered:
                ordered.append(row["study"])
        current = self.study_combo.currentText()
        self.study_combo.blockSignals(True)
        self.study_combo.clear()
        for study in ordered:
            self.study_combo.addItem(study)
        self.study_combo.addItem("All studies")
        if select_newest and newest:
            self.study_combo.setCurrentText(newest)
        elif current and self.study_combo.findText(current) >= 0:
            self.study_combo.setCurrentText(current)
        elif newest:
            self.study_combo.setCurrentText(newest)
        self.study_combo.blockSignals(False)
        self._apply_filter()

    def _set_view_distance(self, distance_cm):
        """Distance comes from the list columns; keep the toolbar toggle hidden."""
        cm = float(distance_cm)
        self.view_distance_cm = cm
        self._set_distance_toggle_visible(False)
        self.title.hide()
        if self.index is not None:
            self._refresh_disk_view(prefer_sample=self.sample)
        self._paint_distance_cells()

    def _set_distance_toggle_visible(self, visible):
        # Data Viewer never shows the top 2/17 buttons or disk title next to them.
        super()._set_distance_toggle_visible(False)
        if hasattr(self, "title"):
            self.title.hide()

    def _shown_rows(self) -> list:
        chosen = self.study_combo.currentText()
        if not chosen or chosen == "All studies":
            filtered = list(self.rows)
        else:
            filtered = [row for row in self.rows if row["study"] == chosen]
        groups = {}
        order = []
        for row in filtered:
            index_file = row.get("index_file")
            sample_n = row.get("sample_n")
            if index_file and sample_n is not None:
                key = ("disk", str(index_file), int(sample_n))
            else:
                key = ("path", row.get("sample"), row.get("disk"), row.get("date"))
            if key not in groups:
                groups[key] = {
                    "study": row["study"],
                    "sample": row["sample"],
                    "disk": row["disk"],
                    "date": row["date"],
                    "index_file": index_file,
                    "sample_n": sample_n,
                    "distances": {},
                }
                order.append(key)
            entry = groups[key]
            distance_cm = row.get("distance_cm")
            if distance_cm is None:
                continue
            try:
                cm = float(distance_cm)
            except (TypeError, ValueError):
                continue
            nearest = 2.0 if abs(cm - 2.0) <= abs(cm - 17.0) else 17.0
            if abs(cm - nearest) > 0.5:
                continue
            entry["distances"][nearest] = row
            if not entry.get("sample") or entry["sample"].startswith("Sample_"):
                entry["sample"] = row["sample"]
            if not entry.get("date"):
                entry["date"] = row["date"]
        shown = []
        for key in order:
            entry = groups[key]
            if not entry["distances"] and entry.get("index_file") is None:
                continue
            shown.append(entry)
        return shown

    def _saxs_waxs_active(self) -> bool:
        return bool(getattr(self, "_saxs_waxs_on", None) and self._saxs_waxs_on())

    def _on_saxs_waxs_clicked(self) -> None:
        self._paint_distance_cells()

    def _distance_button_style(self, *, available: bool, active: bool, both: bool) -> str:
        if not available:
            return (
                "QPushButton { background: #f0f0f0; color: #b0b0b0; border: 1px solid #ddd;"
                " padding: 4px; }"
            )
        if both and active:
            return (
                "QPushButton { background: #e66100; color: #ffffff; border: 2px solid #8a3b00;"
                " font-weight: bold; padding: 4px; }"
            )
        if active:
            return (
                "QPushButton { background: #2ec27e; color: #ffffff; border: 2px solid #1a7a4c;"
                " font-weight: bold; padding: 4px; }"
            )
        return (
            "QPushButton { background: #ffffff; color: #202020; border: 1px solid #888;"
            " padding: 4px; }"
            "QPushButton:hover { background: #e8f0ff; border-color: #0b57d0; }"
        )

    def _ensure_distance_button(self, row_index: int, column: int, cm: float) -> QPushButton:
        widget = self.table.cellWidget(row_index, column)
        if isinstance(widget, QPushButton):
            return widget
        button = QPushButton("%g cm" % cm)
        button.setCursor(Qt.PointingHandCursor)
        button.clicked.connect(
            lambda _checked=False, r=row_index, d=cm: self._distance_button_clicked(r, d)
        )
        self.table.setCellWidget(row_index, column, button)
        # Placeholder item so row selection still covers the column.
        placeholder = QTableWidgetItem("")
        placeholder.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
        self.table.setItem(row_index, column, placeholder)
        return button

    def _distance_button_clicked(self, row_index: int, distance_cm: float) -> None:
        if self._updating_table:
            return
        item = self.table.item(row_index, self.COL_SAMPLE)
        if item is None:
            return
        row = item.data(Qt.UserRole) or {}
        distances = row.get("distances") or {}
        if not any(abs(float(key) - float(distance_cm)) < 0.5 for key in distances):
            return
        # Leaving combined view when a single distance is chosen.
        if getattr(self, "saxs_waxs", None) is not None and self.saxs_waxs.isChecked():
            self.saxs_waxs.setChecked(False)
        self.view_distance_cm = float(distance_cm)
        self.table.selectRow(row_index)
        self._shown_key = None
        self._show_selected()
        self._paint_distance_cells()

    def _paint_distance_cells(self) -> None:
        active = self.view_distance_cm
        both = self._saxs_waxs_active()
        selected_row = None
        for row_index in range(self.table.rowCount()):
            item0 = self.table.item(row_index, self.COL_SAMPLE)
            if item0 is None:
                continue
            row = item0.data(Qt.UserRole) or {}
            distances = row.get("distances") or {}
            row_selected = self._row_is_selected(row_index)
            if row_selected:
                selected_row = row
            for column, value in (
                (self.COL_SAMPLE, row.get("sample", "")),
                (self.COL_DISK, row.get("disk", "")),
                (self.COL_DATE, row.get("date", "")),
            ):
                item = self.table.item(row_index, column)
                if item is None:
                    item = QTableWidgetItem(str(value))
                    if column == self.COL_SAMPLE:
                        item.setData(Qt.UserRole, row)
                    self.table.setItem(row_index, column, item)
                font = item.font()
                font.setBold(row_selected)
                item.setFont(font)
                if row_selected:
                    item.setBackground(QBrush(QColor(11, 87, 208)))
                    item.setForeground(QBrush(QColor(255, 255, 255)))
                else:
                    item.setBackground(QBrush(QColor(255, 255, 255)))
                    item.setForeground(QBrush(QColor(0, 0, 0)))
            for column, cm in self.DISTANCE_COLUMNS.items():
                available = any(abs(float(key) - float(cm)) < 0.5 for key in distances)
                button = self._ensure_distance_button(row_index, column, cm)
                button.setEnabled(available)
                is_active = available and row_selected and (
                    both
                    or (
                        active is not None
                        and abs(float(active) - float(cm)) < 0.5
                    )
                )
                if both and is_active:
                    button.setText("BOTH · %g cm" % cm)
                elif is_active:
                    button.setText("SHOWING · %g cm" % cm)
                else:
                    button.setText("%g cm" % cm)
                button.setStyleSheet(
                    self._distance_button_style(
                        available=available, active=is_active, both=both and row_selected
                    )
                )
        self._update_showing_banner(selected_row, active, both)

    def _update_showing_banner(self, selected_row, active, both: bool) -> None:
        if selected_row is None:
            self.showing_label.setText("Nothing selected")
            self.showing_label.setStyleSheet(
                "font-size: 14px; font-weight: bold; color: #ffffff;"
                " background: #777777; padding: 8px; border-radius: 4px;"
            )
            return
        sample = selected_row.get("sample", "?")
        disk = selected_row.get("disk", "")
        if both:
            self.showing_label.setText(
                "Combine SAXS/WAXS ON — showing BOTH distances for %s (%s):\n"
                "17 cm = SAXS  +  2 cm = WAXS"
                % (sample, disk)
            )
            self.showing_label.setStyleSheet(
                "font-size: 14px; font-weight: bold; color: #ffffff;"
                " background: #e66100; padding: 8px; border-radius: 4px;"
            )
            return
        try:
            cm_text = "%g cm" % float(active)
        except (TypeError, ValueError):
            cm_text = str(active or "?")
        self.showing_label.setText(
            "Showing %s  ·  %s  ·  %s only" % (sample, disk, cm_text)
        )
        self.showing_label.setStyleSheet(
            "font-size: 14px; font-weight: bold; color: #ffffff;"
            " background: #0b57d0; padding: 8px; border-radius: 4px;"
        )

    def _row_is_selected(self, row_index: int) -> bool:
        selected = self.table.selectionModel().selectedRows()
        return any(index.row() == row_index for index in selected)

    def _apply_filter(self, prefer=None) -> None:
        # currentIndexChanged used to pass an int here; ignore that.
        if not isinstance(prefer, (tuple, list)):
            prefer = None
        shown = self._shown_rows()
        self._updating_table = True
        self.table.blockSignals(True)
        self.table.setRowCount(len(shown))
        select_index = 0
        for row_index, row in enumerate(shown):
            for column, value in (
                (self.COL_SAMPLE, row["sample"]),
                (self.COL_DISK, row["disk"]),
                (self.COL_DATE, row["date"]),
            ):
                item = QTableWidgetItem(value)
                if column == self.COL_SAMPLE:
                    item.setData(Qt.UserRole, row)
                self.table.setItem(row_index, column, item)
            if prefer is not None and len(prefer) >= 3:
                if (
                    row.get("index_file") == prefer[0]
                    and row.get("sample_n") == prefer[1]
                ) or row.get("sample") == prefer[2]:
                    select_index = row_index
        self._paint_distance_cells()
        self.table.resizeColumnsToContents()
        self.table.setColumnWidth(self.COL_2CM, max(self.table.columnWidth(self.COL_2CM), 110))
        self.table.setColumnWidth(self.COL_17CM, max(self.table.columnWidth(self.COL_17CM), 110))
        if self.table.rowCount():
            self.table.selectRow(select_index)
        self.table.blockSignals(False)
        self._updating_table = False
        self.session_count.setText(
            "%d sample(s) — click 2 cm / 17 cm to open that distance" % len(shown)
        )
        self._shown_key = None
        if shown:
            self._show_selected()
        else:
            self.showing_label.setText("No samples in this study")
            self.info.setText("No samples in this study.")

    def _selected_row(self):
        selected = self.table.selectionModel().selectedRows()
        if not selected:
            return None
        item = self.table.item(selected[0].row(), self.COL_SAMPLE)
        if item is None:
            return None
        return item.data(Qt.UserRole)

    def _on_cell_clicked(self, row_index: int, column: int) -> None:
        if self._updating_table:
            return
        # Distance columns use their own buttons.
        if column in self.DISTANCE_COLUMNS:
            return
        item = self.table.item(row_index, self.COL_SAMPLE)
        if item is None:
            return
        row = item.data(Qt.UserRole)
        if not row:
            return
        if self.view_distance_cm is None:
            for cm in (2.0, 17.0):
                if any(abs(float(key) - cm) < 0.5 for key in (row.get("distances") or {})):
                    self.view_distance_cm = cm
                    break
        self.table.selectRow(row_index)
        self._shown_key = None
        self._show_selected()
        self._paint_distance_cells()

    def _show_selected(self) -> None:
        row = self._selected_row()
        if not row:
            return
        distances = row.get("distances") or {}
        if self.view_distance_cm is None or not any(
            abs(float(key) - float(self.view_distance_cm)) < 0.5 for key in distances
        ):
            for cm in (2.0, 17.0):
                if any(abs(float(key) - cm) < 0.5 for key in distances):
                    self.view_distance_cm = cm
                    break
        key = (
            row.get("index_file"),
            row.get("sample_n"),
            row.get("sample"),
            self.view_distance_cm,
        )
        if key == self._shown_key:
            self._paint_distance_cells()
            return
        index_file = row.get("index_file")
        if not index_file or not Path(index_file).is_file():
            self.info.setText(
                "This session is not on a saved disk.\n\n%s"
                % ((distances.get(self.view_distance_cm) or {}).get("path") or "")
            )
            self._shown_key = key
            self._paint_distance_cells()
            return
        keep_distance = self.view_distance_cm
        self.load_disk(index_file)
        self.title.hide()
        self._set_distance_toggle_visible(False)
        if keep_distance is not None:
            self.view_distance_cm = float(keep_distance)
        sample_n = row.get("sample_n")
        self._refresh_disk_view(prefer_sample=sample_n)
        if sample_n is not None:
            self.show_sample(sample_n)
        self._shown_key = key
        self._paint_distance_cells()

    def _confirm_delete_password(self, title: str, detail: str) -> bool:
        confirm = QMessageBox.question(
            self,
            title,
            "%s\n\nThis permanently deletes files on this computer.\n"
            "You will be asked for a password." % detail,
        )
        if confirm != QMessageBox.Yes:
            return False
        text, ok = QInputDialog.getText(
            self,
            "Password required",
            "Type the delete password:",
            QLineEdit.Password,
        )
        if not ok:
            return False
        if str(text) != DELETE_PASSWORD:
            QMessageBox.warning(self, "Wrong password", "Delete cancelled.")
            return False
        return True

    def _session_paths_for_row(self, row: dict) -> list[Path]:
        paths = []
        seen = set()
        for source in (row.get("distances") or {}).values():
            if not isinstance(source, dict):
                continue
            raw = str(source.get("path") or "").strip()
            if not raw:
                continue
            path = Path(raw)
            key = str(path).lower()
            if key in seen:
                continue
            seen.add(key)
            paths.append(path)
        return paths

    def _remove_sample_from_index(self, index_file: Path, sample_n) -> None:
        if index_file is None or sample_n is None:
            return
        index = load_index(index_file)
        if not index:
            return
        key = str(int(sample_n))
        samples = index.get("samples")
        if isinstance(samples, dict):
            samples.pop(key, None)
        by_distance = index.get("by_distance_cm")
        if isinstance(by_distance, dict):
            for block in by_distance.values():
                if isinstance(block, dict) and isinstance(block.get("samples"), dict):
                    block["samples"].pop(key, None)
        save_index(index_file, index)

    def _delete_paths(self, paths: list[Path]) -> list[str]:
        removed = []
        for path in paths:
            try:
                if path.is_file():
                    folder = path.parent
                    path.unlink()
                    removed.append(str(path))
                    # Remove empty archive session folder when it only held this file.
                    if folder.name.startswith("session_") and folder.is_dir():
                        leftovers = [p for p in folder.iterdir() if p.name != ".matador_uploaded"]
                        if not leftovers:
                            shutil.rmtree(folder, ignore_errors=True)
                            removed.append(str(folder))
                elif path.is_dir():
                    shutil.rmtree(path)
                    removed.append(str(path))
            except Exception as exc:
                removed.append("FAILED %s (%s)" % (path, exc))
        return removed

    def _delete_selected_scan(self) -> None:
        row = self._selected_row()
        if not row:
            QMessageBox.information(self, "Delete scan", "Select a sample first.")
            return
        paths = self._session_paths_for_row(row)
        detail = "Delete scan %s on %s?\n\n%d session file(s) will be removed." % (
            row.get("sample"),
            row.get("disk"),
            len(paths),
        )
        if not self._confirm_delete_password("Delete scan", detail):
            return
        removed = self._delete_paths(paths)
        self._remove_sample_from_index(row.get("index_file"), row.get("sample_n"))
        self.index = None
        self.index_file = None
        self.sample = None
        self._shown_key = None
        self.reload(select_newest=False)
        QMessageBox.information(
            self,
            "Scan deleted",
            "Removed:\n%s" % ("\n".join(removed) if removed else "(nothing found on disk)"),
        )

    def _delete_selected_study(self) -> None:
        study = self.study_combo.currentText()
        if not study or study == "All studies":
            QMessageBox.information(
                self,
                "Delete study",
                "Choose one study in the Study list first (not All studies).",
            )
            return
        targets = [row for row in self._shown_rows() if row.get("study") == study]
        if not targets:
            QMessageBox.information(self, "Delete study", "No samples found for that study.")
            return
        paths = []
        for row in targets:
            paths.extend(self._session_paths_for_row(row))
        detail = (
            "Delete whole study %s?\n\n"
            "%d sample(s), %d session file(s) will be removed."
            % (study, len(targets), len(paths))
        )
        if not self._confirm_delete_password("Delete study", detail):
            return
        removed = self._delete_paths(paths)
        for row in targets:
            self._remove_sample_from_index(row.get("index_file"), row.get("sample_n"))
        self.index = None
        self.index_file = None
        self.sample = None
        self._shown_key = None
        self.reload(select_newest=True)
        QMessageBox.information(
            self,
            "Study deleted",
            "Removed study %s.\n\n%s"
            % (study, "\n".join(removed[:40]) + ("\n…" if len(removed) > 40 else "")),
        )


def collect_rows(data_root: Path, config: dict) -> list[dict]:
    rows = []
    seen = set()
    disks = data_root / "disks"
    if disks.is_dir():
        for index_path in sorted(disks.glob("*.json"), key=lambda path: path.stat().st_mtime, reverse=True):
            index = load_index(index_path) or {}
            if not index:
                continue
            study_fallback = _blank((index.get("session_params") or {}).get("study_name"), "UNSPECIFIED")
            disk_name = _blank(index.get("name") or index.get("disk_id") or index_path.stem)
            created = _blank(index.get("created"))
            for samples in _sample_groups(index):
                if not isinstance(samples, dict):
                    continue
                for key, record in samples.items():
                    if not isinstance(record, dict):
                        continue
                    if not (record.get("session_file") or record.get("path")):
                        continue
                    path = find_session(config, record)
                    try:
                        sample_n = int(key)
                    except (TypeError, ValueError):
                        sample_n = None
                    attrs = {}
                    if path is not None and path.is_file():
                        seen.add(str(path.resolve()).lower())
                        try:
                            attrs = _session_attrs(path)
                        except Exception:
                            attrs = {}
                    distance = attrs.get("distance_cm") or record.get("distance_cm") or ""
                    distance_cm = None
                    try:
                        distance_cm = float(distance)
                        distance_label = "%g cm" % distance_cm
                    except (TypeError, ValueError):
                        distance_label = _blank(distance)
                    rows.append(
                        {
                            "study": _blank(attrs.get("study_name"), study_fallback),
                            "sample": _blank(
                                attrs.get("specimenId") or attrs.get("sample_id") or record.get("sample"),
                                "Sample_%s" % key,
                            ),
                            "disk": disk_name,
                            "distance": distance_label,
                            "distance_cm": distance_cm,
                            "date": _blank(attrs.get("acquisition_date"), created),
                            "file": path.name if path is not None else _blank(record.get("session_file")),
                            "path": str(path) if path is not None else "",
                            "index_file": index_path,
                            "sample_n": sample_n,
                        }
                    )
    for folder in (data_root / "measurements", data_root / "archive" / "measurements"):
        if not folder.is_dir():
            continue
        for path in folder.rglob("*.h5"):
            try:
                key = str(path.resolve()).lower()
            except OSError:
                continue
            if key in seen:
                continue
            try:
                attrs = _session_attrs(path)
            except Exception:
                continue
            seen.add(key)
            distance_cm = None
            try:
                distance_cm = float(attrs.get("distance_cm") or "")
                distance_label = "%g cm" % distance_cm
            except (TypeError, ValueError):
                distance_label = _blank(attrs.get("distance_cm"))
            rows.append(
                {
                    "study": _blank(attrs.get("study_name"), "UNSPECIFIED"),
                    "sample": _blank(attrs.get("specimenId") or attrs.get("sample_id"), path.stem),
                    "disk": "",
                    "distance": distance_label,
                    "distance_cm": distance_cm,
                    "date": _blank(attrs.get("acquisition_date")),
                    "file": path.name,
                    "path": str(path),
                    "index_file": None,
                    "sample_n": None,
                }
            )
    rows.sort(key=lambda row: (row["date"], row["disk"], row["sample"]), reverse=True)
    return rows


def main() -> int:
    app = QApplication(sys.argv)
    root = resolve_data_root()
    if not root.is_dir():
        QMessageBox.critical(
            None,
            "Data Viewer",
            "Data folder was not found:\n%s" % root,
        )
        return 1
    window = DataViewer(root)
    window.show()
    return app.exec_()


if __name__ == "__main__":
    raise SystemExit(main())
