"""First-start USB install guide.

Asks for the machine name, checks Pixet / Kinesis / FTDI, then connects the
source shutter, beamstop, rotation motor, Thorlabs stage, and Advacam detectors.
Cancel leaves the machine uncommitted. Proceed writes setups/<name>.json.
"""

from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path

import numpy as np
from PyQt5.QtCore import Qt, QThread, pyqtSignal
from PyQt5.QtGui import QImage, QPixmap
from PyQt5.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QStackedWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

PIXET_DIR = Path(r"C:\Program Files\PIXet Pro")
KINESIS_DIR = Path(r"C:\Program Files\Thorlabs\Kinesis")
_NAME_OK = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-")


def _config_dir() -> Path:
    return Path(__file__).resolve().parents[3] / "resources" / "config"


def _install_root() -> Path:
    # .../app/src/difra/gui/main_window_ext/technical -> Ulster_Copper_2
    return Path(__file__).resolve().parents[6]


def _pending_path() -> Path:
    return _config_dir() / "install_guide_pending.json"


def _complete_path() -> Path:
    return _config_dir() / "install_guide_complete.json"


def install_guide_pending() -> bool:
    return _pending_path().is_file()


def install_guide_complete_name():
    path = _complete_path()
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    name = str((data or {}).get("name") or "").strip()
    return name or None


def _read_json(path: Path):
    try:
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        pass
    return {}


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=4) + "\n", encoding="utf-8")


def _com_ports():
    try:
        from serial.tools import list_ports
    except Exception:
        return []
    found = []
    for entry in list_ports.comports():
        device = str(getattr(entry, "device", "") or "").strip().upper()
        if device:
            found.append(device)
    return sorted(set(found))


def _ftdi_serials():
    try:
        import ftd2xx
    except Exception:
        root = _install_root() / "runtime-packages"
        if root.is_dir() and str(root) not in sys.path:
            sys.path.insert(0, str(root))
        try:
            import ftd2xx
        except Exception:
            return []
    try:
        listed = ftd2xx.listDevices() or []
    except Exception:
        return []
    names = []
    for item in listed:
        if isinstance(item, bytes):
            names.append(item.decode(errors="replace"))
        else:
            names.append(str(item))
    return names


def _vendor_installer(hints):
    vendor = _install_root() / "vendor"
    if not vendor.is_dir():
        return None
    for path in vendor.iterdir():
        if not path.is_file():
            continue
        low = path.name.lower()
        if low.endswith((".exe", ".msi")) and any(hint in low for hint in hints):
            return path
    return None


class _Job(QThread):
    finished_ok = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, fn):
        super().__init__()
        self._fn = fn

    def run(self):
        try:
            self.finished_ok.emit(self._fn())
        except Exception as exc:
            self.failed.emit(str(exc))


class InstallGuide(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Ulster XRD install")
        self.resize(760, 560)
        self.state = {
            "name": "",
            "source": "",
            "beamstop_port": "",
            "rotation_port": "",
            "thorlabs_serial": "",
            "primary": "",
            "secondary": "",
        }
        self._jobs = []
        self._shutter = None
        self._beamstop_in = False
        self._ports_before = []
        self._ftdi_before = []

        root = QVBoxLayout(self)
        self.stack = QStackedWidget()
        root.addWidget(self.stack, 1)
        self.note = QTextEdit()
        self.note.setReadOnly(True)
        self.note.setMinimumHeight(120)
        root.addWidget(self.note)

        buttons = QHBoxLayout()
        self.back_btn = QPushButton("Back")
        self.proceed_btn = QPushButton("Proceed")
        self.cancel_btn = QPushButton("Cancel")
        buttons.addWidget(self.back_btn)
        buttons.addStretch(1)
        buttons.addWidget(self.cancel_btn)
        buttons.addWidget(self.proceed_btn)
        root.addLayout(buttons)

        self._build_name()
        self._build_programs()
        self._build_source()
        self._build_beamstop()
        self._build_rotation()
        self._build_thorlabs()
        self._build_advacam()

        self.back_btn.clicked.connect(self._back)
        self.proceed_btn.clicked.connect(self._proceed)
        self.cancel_btn.clicked.connect(self.reject)
        self.stack.currentChanged.connect(lambda _i: self._refresh_nav())
        self._refresh_nav()
        self._log("Name this machine. There is no Xena / Moli choice.")

    def _log(self, text):
        self.note.append(str(text))

    def _page(self, title, body_widgets):
        page = QWidget()
        layout = QVBoxLayout(page)
        heading = QLabel(title)
        heading.setStyleSheet("font-size: 18px; font-weight: 600;")
        layout.addWidget(heading)
        for widget in body_widgets:
            layout.addWidget(widget)
        layout.addStretch(1)
        self.stack.addWidget(page)
        return page

    def _build_name(self):
        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("XENA")
        self._page("Machine name", [QLabel("This name is the only setup."), self.name_edit])

    def _build_programs(self):
        self.program_label = QLabel("Checking Pixet Pro, Thorlabs Kinesis, and the FTDI driver.")
        self.program_label.setWordWrap(True)
        recheck = QPushButton("Check again")
        install = QPushButton("Run installer for anything missing")
        recheck.clicked.connect(self._check_programs)
        install.clicked.connect(self._install_missing_programs)
        self._page("Required programs", [self.program_label, recheck, install])

    def _build_source(self):
        find = QPushButton("I plugged in the source USB — find it")
        open_btn = QPushButton("Open shutter")
        close_btn = QPushButton("Close shutter")
        find.clicked.connect(self._find_source)
        open_btn.clicked.connect(lambda: self._shutter(True))
        close_btn.clicked.connect(lambda: self._shutter(False))
        self.source_label = QLabel("No source yet.")
        self.source_label.setWordWrap(True)
        self._page(
            "Source shutter",
            [
                QLabel("Plug in the source USB. The new FTDI device is the ISG250 shutter."),
                find,
                self.source_label,
                open_btn,
                close_btn,
            ],
        )

    def _build_beamstop(self):
        find = QPushButton("I plugged in the beamstop USB — find the COM port")
        move = QPushButton("Beamstop in / out")
        find.clicked.connect(self._find_beamstop)
        move.clicked.connect(self._toggle_beamstop)
        self.beamstop_label = QLabel("No beamstop port yet. In will be 90 degrees.")
        self.beamstop_label.setWordWrap(True)
        self._page("Beamstop", [find, self.beamstop_label, move])

    def _build_rotation(self):
        find = QPushButton("I plugged in the rotation USB — find the COM port")
        plus = QPushButton("Rotate +")
        minus = QPushButton("Rotate −")
        find.clicked.connect(self._find_rotation)
        plus.clicked.connect(lambda: self._rotate(1))
        minus.clicked.connect(lambda: self._rotate(-1))
        self.rotation_label = QLabel("No rotation port yet. Speeds and distances stay as on this bench.")
        self.rotation_label.setWordWrap(True)
        self._page("Rotation", [find, self.rotation_label, plus, minus])

    def _build_thorlabs(self):
        self.stage_serial = QLineEdit()
        self.stage_serial.setPlaceholderText("Thorlabs serial number")
        home_x = QPushButton("Home X")
        home_y = QPushButton("Home Y")
        home_x.clicked.connect(lambda: self._home_stage("x"))
        home_y.clicked.connect(lambda: self._home_stage("y"))
        self.stage_label = QLabel("")
        self.stage_label.setWordWrap(True)
        self._page(
            "Thorlabs stage",
            [QLabel("Kinesis must be installed. Enter the stage serial if it is not filled in."), self.stage_serial, home_x, home_y, self.stage_label],
        )

    def _build_advacam(self):
        self.primary_edit = QLineEdit()
        self.primary_edit.setPlaceholderText("Primary serial from Pixet Pro")
        self.secondary_edit = QLineEdit()
        self.secondary_edit.setPlaceholderText("Secondary serial from Pixet Pro")
        connect = QPushButton("Connect and show images")
        swap = QPushButton("Swap primary and secondary")
        connect.clicked.connect(self._connect_detectors)
        swap.clicked.connect(self._swap_detectors)
        self.primary_view = QLabel("Primary")
        self.secondary_view = QLabel("Secondary")
        for view in (self.primary_view, self.secondary_view):
            view.setMinimumSize(220, 180)
            view.setAlignment(Qt.AlignCenter)
            view.setStyleSheet("background: #111; color: #ddd;")
        row = QWidget()
        row_layout = QHBoxLayout(row)
        row_layout.addWidget(self.primary_view)
        row_layout.addWidget(self.secondary_view)
        self._page(
            "Advacam detectors",
            [
                QLabel("Read both serial numbers in Pixet Pro. The bad-pixel mask stays off."),
                self.primary_edit,
                self.secondary_edit,
                connect,
                swap,
                row,
            ],
        )

    def _refresh_nav(self):
        index = self.stack.currentIndex()
        self.back_btn.setEnabled(index > 0)
        self.proceed_btn.setText("Finish" if index == self.stack.count() - 1 else "Proceed")

    def _back(self):
        index = self.stack.currentIndex()
        if index > 0:
            self.stack.setCurrentIndex(index - 1)

    def _proceed(self):
        index = self.stack.currentIndex()
        if index == 0 and not self._accept_name():
            return
        if index == 1:
            self._check_programs()
        if index == 2 and not self.state["source"]:
            QMessageBox.warning(self, "Source", "Plug in the source and find the FTDI device first.")
            return
        if index == 3 and not self.state["beamstop_port"]:
            QMessageBox.warning(self, "Beamstop", "Plug in the beamstop and find its COM port first.")
            return
        if index == 4 and not self.state["rotation_port"]:
            QMessageBox.warning(self, "Rotation", "Plug in the rotation USB and find its COM port first.")
            return
        if index == 5:
            serial = self.stage_serial.text().strip()
            if not serial:
                QMessageBox.warning(self, "Thorlabs", "Enter the Thorlabs serial number.")
                return
            self.state["thorlabs_serial"] = serial
        if index == 6:
            primary = self.primary_edit.text().strip()
            secondary = self.secondary_edit.text().strip()
            if not primary or not secondary:
                QMessageBox.warning(self, "Advacam", "Enter both detector serial numbers.")
                return
            self.state["primary"] = primary
            self.state["secondary"] = secondary
            self._save()
            self.accept()
            return
        self._snapshot_devices()
        self.stack.setCurrentIndex(index + 1)

    def _accept_name(self):
        name = self.name_edit.text().strip()
        if not name or any(ch not in _NAME_OK for ch in name):
            QMessageBox.warning(self, "Name", "Use letters, numbers, _ or -.")
            return False
        self.state["name"] = name
        self._log("Machine name: %s" % name)
        return True

    def _snapshot_devices(self):
        self._ports_before = _com_ports()
        self._ftdi_before = _ftdi_serials()

    def showEvent(self, event):
        super().showEvent(event)
        self._check_programs()
        self._fill_stage_serial()

    def _check_programs(self):
        pixet = PIXET_DIR.is_dir()
        kinesis = KINESIS_DIR.is_dir()
        ftdi = bool(_ftdi_serials()) or Path(r"C:\Windows\System32\ftd2xx.dll").is_file()
        lines = [
            "Pixet Pro: %s" % ("installed" if pixet else "missing"),
            "Thorlabs Kinesis: %s" % ("installed" if kinesis else "missing"),
            "FTDI driver: %s" % ("installed" if ftdi else "missing"),
        ]
        self.program_label.setText("\n".join(lines))
        self._log("\n".join(lines))
        return pixet and kinesis and ftdi

    def _install_missing_programs(self):
        import subprocess

        jobs = []
        if not PIXET_DIR.is_dir():
            jobs.append(("Pixet Pro", _vendor_installer(("pixet", "advacam"))))
        if not KINESIS_DIR.is_dir():
            jobs.append(("Kinesis", _vendor_installer(("kinesis", "thorlabs"))))
        ftdi_ok = Path(r"C:\Windows\System32\ftd2xx.dll").is_file()
        if not ftdi_ok:
            jobs.append(("FTDI", _vendor_installer(("ftdi", "cdm"))))
        if not jobs:
            self._log("All three programs are already installed.")
            return
        for label, path in jobs:
            if path is None:
                self._log("%s installer was not found under vendor\\." % label)
                continue
            self._log("Starting %s" % path)
            subprocess.Popen([str(path)])  # noqa: S603 - local vendor installer
        self._log("Finish each installer, then press Check again.")

    def _run(self, fn, on_ok):
        job = _Job(fn)
        self._jobs.append(job)

        def ok(value, _job=job):
            on_ok(value)
            self._jobs = [item for item in self._jobs if item is not _job]

        def bad(message, _job=job):
            self._log(message)
            QMessageBox.warning(self, "Install", message)
            self._jobs = [item for item in self._jobs if item is not _job]

        job.finished_ok.connect(ok)
        job.failed.connect(bad)
        job.start()

    def _find_source(self):
        current = _ftdi_serials()
        fresh = [item for item in current if item not in self._ftdi_before] or current
        if not fresh:
            self._log("No FTDI device. Plug in the source USB and try again.")
            return
        self.state["source"] = fresh[-1]
        self.source_label.setText("Source: %s" % self.state["source"])
        self._log("Source FTDI device: %s" % self.state["source"])

    def _shutter(self, open_it):
        def work():
            from difra.hardware.isg250 import ISG250Controller

            if self._shutter is None or not getattr(self._shutter, "connected", False):
                self._shutter = ISG250Controller(config={"isg250": {"enabled": True}})
                self._shutter.connect()
            self._shutter.set_shutter(bool(open_it), force=True)
            return "open" if open_it else "closed"

        self._run(work, lambda state: self._log("Shutter %s" % state))

    def _new_port(self):
        current = _com_ports()
        fresh = [item for item in current if item not in self._ports_before]
        return fresh[-1] if fresh else ""

    def _find_beamstop(self):
        port = self._new_port()
        if not port:
            self._log("No new COM port. Plug in the beamstop USB and try again.")
            return
        self.state["beamstop_port"] = port
        from difra.gui.main_window_ext.technical.map_stage import set_beamstop_port

        set_beamstop_port(port)
        self.beamstop_label.setText("Beamstop: %s. In = 90 degrees." % port)
        self._log("Beamstop port %s" % port)

    def _toggle_beamstop(self):
        if not self.state["beamstop_port"]:
            self._find_beamstop()
        if not self.state["beamstop_port"]:
            return
        self._beamstop_in = not self._beamstop_in
        angle = 90 if self._beamstop_in else 0

        def work():
            from difra.gui.main_window_ext.technical.map_stage import beamstop_move

            return beamstop_move(angle, settle_s=0.5)

        self._run(work, lambda moved: self._log("Beamstop commanded to %s°" % moved))

    def _find_rotation(self):
        port = self._new_port()
        if not port or port == self.state["beamstop_port"]:
            others = [item for item in _com_ports() if item != self.state["beamstop_port"]]
            port = others[-1] if others and not port else port
        if not port:
            self._log("No new COM port. Plug in the rotation USB and try again.")
            return
        self.state["rotation_port"] = port
        self.rotation_label.setText("Rotation: %s" % port)
        self._log("Rotation port %s" % port)

    def _rotate(self, direction):
        port = self.state["rotation_port"]
        if not port:
            self._find_rotation()
            port = self.state["rotation_port"]
        if not port:
            return

        def work():
            from difra.gui.main_window_ext.technical.degree_motor import DegreeMotor

            template = _template_setup()
            block = template.get("degree_motor") if isinstance(template.get("degree_motor"), dict) else {}
            motor = DegreeMotor(
                port=port,
                baud=int(block.get("baud", 115200)),
                current_ma=float(block.get("current_ma", 600)),
                speed_deg_s=float(block.get("speed_deg_s", 10)),
                accel_deg_s2=float(block.get("accel_deg_s2", 30)),
                axis=str(block.get("axis", "Z") or "Z"),
                steps_per_mm=float(block.get("steps_per_mm", 200)),
                microsteps=int(block.get("microsteps", 8)),
                invert_direction=bool(block.get("invert_direction", True)),
            )
            motor.connect()
            try:
                motor.move_degrees(5, direction)
            finally:
                motor.close()
            return direction

        self._run(work, lambda way: self._log("Rotation %s" % ("+" if way > 0 else "−")))

    def _fill_stage_serial(self):
        template = _template_setup()
        stages = template.get("translation_stages") or []
        if stages and isinstance(stages[0], dict) and not self.stage_serial.text().strip():
            self.stage_serial.setText(str(stages[0].get("id") or ""))
        if KINESIS_DIR.is_dir():
            self.stage_label.setText("Kinesis folder found.")
        else:
            self.stage_label.setText("Kinesis folder was not found. Install it on the programs page.")

    def _home_stage(self, axis):
        serial = self.stage_serial.text().strip() or self.state["thorlabs_serial"]
        if not serial:
            QMessageBox.warning(self, "Thorlabs", "Enter the serial number first.")
            return

        def work():
            from difra.hardware.xystages import XYStageLibController

            stage = XYStageLibController({"id": serial, "alias": "XY_STAGE", "type": "Kinesis"})
            if not stage.init_stage():
                raise RuntimeError("Kinesis did not connect to %s" % serial)
            try:
                stage.home_stage(axis=axis)
            finally:
                try:
                    stage.deinit()
                except Exception:
                    pass
            return axis

        self._run(work, lambda name: self._log("Homed %s" % str(name).upper()))

    def _swap_detectors(self):
        primary = self.primary_edit.text()
        self.primary_edit.setText(self.secondary_edit.text())
        self.secondary_edit.setText(primary)
        self._log("Swapped primary and secondary. Connect again to refresh the images.")

    def _connect_detectors(self):
        primary = self.primary_edit.text().strip()
        secondary = self.secondary_edit.text().strip()
        if not primary or not secondary:
            QMessageBox.warning(self, "Advacam", "Enter both serial numbers from Pixet Pro.")
            return

        def work():
            frames = {}
            for alias, serial in (("PRIMARY", primary), ("SECONDARY", secondary)):
                frames[alias] = _grab_detector(alias, serial)
            return frames

        def show(frames):
            self.state["primary"] = primary
            self.state["secondary"] = secondary
            _show_frame(self.primary_view, frames.get("PRIMARY"), "Primary")
            _show_frame(self.secondary_view, frames.get("SECONDARY"), "Secondary")
            self._log("Detectors connected. Bad-pixel mask will be saved off.")

        self._run(work, show)

    def _save(self):
        name = self.state["name"]
        setup = _template_setup()
        setup["name"] = name
        setup["bad_pixel_mask"] = False
        setup["beamstop_in_deg"] = 90
        setup["beamstop_port"] = self.state["beamstop_port"]
        motor = setup.get("degree_motor") if isinstance(setup.get("degree_motor"), dict) else {}
        motor["port"] = self.state["rotation_port"]
        setup["degree_motor"] = motor
        stages = setup.get("translation_stages") if isinstance(setup.get("translation_stages"), list) else []
        if stages and isinstance(stages[0], dict):
            stages[0]["id"] = self.state["thorlabs_serial"]
        setup["translation_stages"] = stages
        setup["active_translation_stages"] = [self.state["thorlabs_serial"]]
        detectors = setup.get("detectors") if isinstance(setup.get("detectors"), list) else []
        for detector in detectors:
            if not isinstance(detector, dict):
                continue
            alias = str(detector.get("alias") or "").upper()
            if alias == "PRIMARY":
                detector["id"] = self.state["primary"]
            elif alias == "SECONDARY":
                detector["id"] = self.state["secondary"]
        setup["detectors"] = detectors
        setup["active_detectors"] = [self.state["primary"], self.state["secondary"]]
        isg = setup.get("isg250") if isinstance(setup.get("isg250"), dict) else {}
        isg["enabled"] = True
        isg["serial"] = self.state["source"]
        setup["isg250"] = isg

        cfg = _config_dir()
        _write_json(cfg / "setups" / ("%s.json" % name), setup)
        for filename in ("global.json", "main.json", "main_win.json"):
            path = cfg / filename
            data = _read_json(path)
            if isinstance(data, dict) and data:
                data["default_setup"] = name
                _write_json(path, data)
        from difra.gui.main_window_ext.technical.map_stage import set_beamstop_port

        set_beamstop_port(self.state["beamstop_port"])
        _write_json(_complete_path(), {"name": name})
        pending = _pending_path()
        if pending.is_file():
            pending.unlink()
        self._log("Saved setup %s. Bad-pixel mask is off. Beamstop in is 90 degrees." % name)


def _template_setup():
    setups = _config_dir() / "setups"
    for name in ("Xena2.json", "Xena.json"):
        path = setups / name
        data = _read_json(path)
        if data:
            return data
    for path in sorted(setups.glob("*.json")):
        data = _read_json(path)
        if data:
            return data
    return {}


def _grab_detector(alias, serial):
    from difra.hardware.detector_pixet_sidecar_controller import PixetSidecarDetectorController

    config = {
        "type": "Pixet",
        "alias": alias,
        "id": serial,
        "pixet_sdk_path": str(PIXET_DIR),
        "size": {"width": 256, "height": 256},
    }
    ctrl = PixetSidecarDetectorController(alias, (256, 256), config)
    if not ctrl.init_detector():
        raise RuntimeError("%s did not initialize. Sidecar must be running and Pixet Pro installed." % alias)
    try:
        result = ctrl._rpc(
            "capture_frame",
            {"alias": alias, "exposure_s": 0.2, "frames": 1},
            timeout_s=40,
        )
    finally:
        ctrl.deinit_detector()
    frame = (result or {}).get("frame")
    if frame is None:
        raise RuntimeError("%s returned no image." % alias)
    return np.asarray(frame, dtype=np.float64)


def _show_frame(label, frame, title):
    if frame is None or getattr(frame, "size", 0) == 0:
        label.setText("%s: no image" % title)
        return
    data = np.asarray(frame, dtype=np.float64)
    if data.ndim != 2:
        label.setText("%s: unexpected image" % title)
        return
    span = float(np.nanmax(data) - np.nanmin(data))
    if span <= 0:
        span = 1.0
    gray = ((data - np.nanmin(data)) * (255.0 / span)).clip(0, 255).astype(np.uint8)
    height, width = gray.shape
    image = QImage(gray.data, width, height, width, QImage.Format_Grayscale8).copy()
    label.setPixmap(QPixmap.fromImage(image).scaled(220, 180, Qt.KeepAspectRatio, Qt.SmoothTransformation))
    label.setText("")


def run_install_guide(parent=None) -> bool:
    dialog = InstallGuide(parent)
    return dialog.exec_() == QDialog.Accepted
