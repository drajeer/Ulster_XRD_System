"""Run the hardware connection checklist before Welcome / setup selection."""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from typing import Any, Dict, Optional

from PyQt5.QtCore import QEventLoop, QSettings
from PyQt5.QtWidgets import QApplication

from difra.gui.main_window_ext.technical.startup_connection_dialog import (
    StartupConnectionDialog,
)

logger = logging.getLogger(__name__)

# Set by run_startup_connection_preflight(); MainWindow skips a second popup when set.
_PREFLIGHT_RESULT: Optional[str] = None


def preflight_result() -> Optional[str]:
    """'ok', 'continue', 'stop', or None if preflight did not run."""
    return _PREFLIGHT_RESULT


_ROTATION_HOMED = False
_CHECKLIST_ROTATION_DEG = None


def rotation_homed_on_checklist() -> bool:
    """True when the checklist finished the camera rotation home and the move to AgBh."""
    return _ROTATION_HOMED


def checklist_rotation_deg():
    """Degrees from home after the checklist move, or None."""
    return _CHECKLIST_ROTATION_DEG


def preflight_already_done() -> bool:
    return _PREFLIGHT_RESULT in ("ok", "continue")


def _config_dir() -> Path:
    # .../app/src/difra/resources/config
    return Path(__file__).resolve().parents[3] / "resources" / "config"


def _read_json(path: Path) -> Dict[str, Any]:
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        logger.debug("Could not read %s", path, exc_info=True)
    return {}


def load_preflight_config() -> Dict[str, Any]:
    """Merge global + lastSetup (or Xena2) without prompting for a profile."""
    cfg_dir = _config_dir()
    global_cfg = _read_json(cfg_dir / "global.json")
    setups_dir = cfg_dir / "setups"
    # Hardware checklist runs before Welcome. lastSetup is still "Xena", and
    # Xena.json has degree_motor port COM8. This bench is Xena2 on COM12.
    settings = QSettings("EOSDx", "DiFRA")
    stale = settings.value("lastSetup", type=str)
    setup_name = global_cfg.get("default_setup") or "Xena2"
    if stale and stale != setup_name:
        logger.info(
            "Hardware preflight uses %s (saved lastSetup %s is not used for COM)",
            setup_name,
            stale,
        )
        settings.setValue("lastSetup", setup_name)
    setup_path = setups_dir / ("%s.json" % setup_name)
    if not setup_path.exists():
        for fallback in ("Xena2", "Xena", "Moli"):
            candidate = setups_dir / ("%s.json" % fallback)
            if candidate.exists():
                setup_name = fallback
                setup_path = candidate
                break
    setup_cfg = _read_json(setup_path)
    merged = dict(global_cfg)
    merged.update(setup_cfg)
    if os.name == "nt":
        legacy = _read_json(cfg_dir / "main_win.json") or _read_json(cfg_dir / "main.json")
        for key in (
            "difra_base_folder",
            "technical_folder",
            "technical_archive_folder",
            "measurements_folder",
            "measurements_archive_folder",
            "old_format_export_folder",
            "technical_archive_mirror_folder",
            "measurements_archive_mirror_folder",
            "session_archive_mirror_folder",
        ):
            if legacy.get(key):
                merged[key] = legacy[key]
    merged["_preflight_setup_name"] = setup_name
    return merged


def _motor_kwargs(config: Dict[str, Any]) -> Dict[str, Any]:
    from difra.gui.main_window_ext.technical.degree_motor import (
        MOTOR_ACCEL,
        MOTOR_AXIS,
        MOTOR_BAUD,
        MOTOR_CURRENT,
        MOTOR_MICROSTEPS,
        MOTOR_STEPS_PER_MM,
    )

    block = config.get("degree_motor") if isinstance(config.get("degree_motor"), dict) else {}

    def _number(key, default):
        try:
            value = float(block.get(key, default))
        except (TypeError, ValueError):
            return default
        return value if value > 0 else default

    invert_raw = block.get("invert_direction", True)
    if isinstance(invert_raw, str):
        invert = invert_raw.strip().lower() not in {"0", "false", "off", "no"}
    else:
        invert = bool(invert_raw)
    return {
        "port": str(block.get("port", "COM12")),
        "baud": int(block.get("baud", MOTOR_BAUD)),
        "current_ma": _number("current_ma", MOTOR_CURRENT),
        "speed_deg_s": _number("speed_deg_s", 10.0),
        "accel_deg_s2": _number("accel_deg_s2", MOTOR_ACCEL),
        "axis": str(block.get("axis", MOTOR_AXIS) or MOTOR_AXIS).upper()[:1] or MOTOR_AXIS,
        "steps_per_mm": _number("steps_per_mm", MOTOR_STEPS_PER_MM),
        "microsteps": int(_number("microsteps", float(MOTOR_MICROSTEPS))),
        "invert_direction": invert,
    }


def _home_rotation_now(motor, config, on_status):
    """Camera red-line home, then AgBh at the detector. Returns (ok, detail, degrees).

    Runs on the checklist thread, before the main window exists. The XY stage is
    not moved here; the Home button still sends the stage to start.
    """
    import cv2
    from types import SimpleNamespace

    from difra.gui.main_window_ext.technical.transmission_map_window import (
        TransmissionMapWindow,
    )
    from difra.gui.views.live_camera_view import CAMERA_NAME, list_video_devices

    cap = None
    try:
        index = None
        for dev_index, dev_name in list_video_devices():
            if dev_name == CAMERA_NAME or CAMERA_NAME in str(dev_name):
                index = dev_index
                break
        if index is None:
            return False, "camera %s not found" % CAMERA_NAME, None
        cap = cv2.VideoCapture(index, cv2.CAP_MSMF)
        if not cap.isOpened():
            return False, "could not open %s" % CAMERA_NAME, None
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1920)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 1080)
        for _warm in range(8):
            cap.read()
        block = config.get("degree_motor") if isinstance(config, dict) else None
        if not isinstance(block, dict):
            block = {}
        try:
            home_speed = float(block.get("home_speed_deg_s", 10.0))
        except (TypeError, ValueError):
            home_speed = 10.0
        if home_speed <= 0:
            home_speed = 10.0
        notes = {"last": ""}

        def status(msg):
            notes["last"] = str(msg or "")
            on_status(notes["last"])

        def grab():
            if cap is None:
                return None
            ok, img = cap.read()
            return img if ok else None

        panel = TransmissionMapWindow.__new__(TransmissionMapWindow)
        panel.motor = motor
        panel.owner = SimpleNamespace(config=config)
        panel._abort = False
        panel._rotation_homing = False
        panel.rotation_deg = None
        panel._home_speed = home_speed
        panel._pending_home_done = False
        panel.stage_to_start_now = lambda *args, **kwargs: True
        panel._set_status = status
        panel._camera_frame = grab
        panel._rotation_home_worker(ask_photos=False)
        last = notes["last"]
        if not last.startswith("Rotation home done"):
            return False, last or "rotation home did not finish", None
        # Place A is disk index 1. Same move as a disk click: AgBh at the detector.
        on_status("Moving rotation to AgBh")
        panel._turn_to_detector(1)
        last = notes["last"]
        angle = panel.rotation_deg
        if angle is not None and "at the detector" in last:
            return True, last, float(angle)
        return False, last or "could not move to AgBh", None
    except Exception as exc:
        logger.exception("Checklist rotation home failed")
        return False, str(exc), None
    finally:
        if cap is not None:
            try:
                cap.release()
            except Exception:
                pass


def run_startup_connection_preflight(parent=None) -> str:
    """Show the connection checklist as the first UI; return 'ok'|'continue'|'stop'."""
    global _PREFLIGHT_RESULT

    app = QApplication.instance()
    config = load_preflight_config()
    setup_name = config.get("_preflight_setup_name", "?")
    logger.info("Hardware preflight using setup %s (before Welcome)", setup_name)

    dlg = StartupConnectionDialog(parent)
    dlg.setWindowTitle("Hardware startup")
    dlg.subhead.setText(
        "Checking connections before setup selection (using %s)." % setup_name
    )
    from difra.gui.main_window_ext.technical.startup_connection_dialog import (
        STARTUP_STEPS,
    )

    for key, _title in STARTUP_STEPS:
        dlg.set_pending(key)
    dlg.show_running()
    dlg.show()
    dlg.raise_()
    dlg.activateWindow()

    expected = ["xy_stage", "detectors", "beamstop", "rotation", "he_home", "rot_home"]
    from difra.hardware.isg250 import settings_from_config

    isg_on = bool(settings_from_config(config)["enabled"])
    if isg_on:
        expected.append("isg250")
    else:
        dlg.set_skipped("isg250", "disabled in config")

    state = {"settled": False, "decision": None}
    loop = QEventLoop()

    def report(key: str, ok: bool, detail: str = "") -> None:
        # Queued to GUI thread via signal (do not use QTimer from workers).
        dlg.bridge.report.emit(str(key), bool(ok), str(detail or ""))

    def progress(key: str, message: str) -> None:
        dlg.bridge.progress.emit(str(key), str(message or ""))
        logger.info("Preflight: %s", message)

    def maybe_finish() -> None:
        if state["settled"]:
            return
        results = dlg.results()
        for key in expected:
            value = results.get(key)
            if value is None or value == "pending":
                return
        state["settled"] = True
        failed = [k for k in expected if results.get(k) == "fail"]
        if not failed:
            dlg.show_success()
        else:
            from difra.gui.main_window_ext.technical.startup_connection_dialog import (
                STARTUP_STEPS,
            )

            titles = dict(STARTUP_STEPS)
            dlg.show_failure([titles.get(k, k) for k in failed])

    def on_continue():
        state["decision"] = "continue"
        loop.quit()

    def on_stop():
        state["decision"] = "stop"
        loop.quit()

    def on_ok():
        state["decision"] = "ok"
        loop.quit()

    dlg.set_finish_hook(maybe_finish)
    dlg.continue_requested.connect(on_continue)
    dlg.stop_requested.connect(on_stop)
    dlg.acknowledged.connect(on_ok)

    def stage_path_worker():
        """Connect-only: open stage/detectors, do not jog to stage_start here."""
        client = None
        try:
            from difra.hardware.hardware_client_direct import DirectHardwareClient

            progress("xy_stage", "Initializing XY stage (no move)…")
            client = DirectHardwareClient(config)
            try:
                motion_ok = bool(client.initialize_motion())
            except Exception as exc:
                motion_ok = False
                report("xy_stage", False, str(exc))
            else:
                detail = ""
                if motion_ok:
                    try:
                        pos = client.get_xy_position()
                        detail = "at X=%.3f Y=%.3f" % (float(pos[0]), float(pos[1]))
                    except Exception:
                        detail = "connected"
                report(
                    "xy_stage",
                    motion_ok,
                    detail if motion_ok else "initialize_motion failed",
                )
            progress("detectors", "Initializing detectors…")
            try:
                det_ok = bool(client.initialize_detector())
            except Exception as exc:
                det_ok = False
                report("detectors", False, str(exc))
            else:
                report("detectors", det_ok, "" if det_ok else "initialize_detector failed")
        except Exception as exc:
            report("xy_stage", False, str(exc))
            report("detectors", False, str(exc))
        finally:
            if client is not None:
                try:
                    client.deinitialize()
                except Exception:
                    logger.debug("Preflight deinitialize failed", exc_info=True)

    def beamstop_worker():
        try:
            from difra.gui.main_window_ext.technical.map_stage import (
                BEAMSTOP_OUT_DEG,
                _beamstop_close,
                beamstop_move,
            )

            progress("beamstop", "Opening COM6, moving to OUT…")
            moved = beamstop_move(
                BEAMSTOP_OUT_DEG,
                on_status=lambda msg: progress("beamstop", msg),
            )
            report("beamstop", True, "OUT %d°" % int(moved))
            try:
                _beamstop_close()
            except Exception:
                pass
        except Exception as exc:
            report("beamstop", False, str(exc))
            try:
                from difra.gui.main_window_ext.technical.map_stage import _beamstop_close

                _beamstop_close()
            except Exception:
                pass

    def rotation_worker():
        """Open COM12, home the He tube, then home rotation on the red line."""
        global _ROTATION_HOMED, _CHECKLIST_ROTATION_DEG
        motor = None
        try:
            from difra.gui.main_window_ext.technical.degree_motor import DegreeMotor
            from difra.gui.main_window_ext.technical.he_tube_stage import (
                he_tube_settings,
                startup_home_and_apply,
            )

            progress("rotation", "Connecting COM12…")
            motor = DegreeMotor(**_motor_kwargs(config))
            motor.connect(on_status=lambda msg: progress("rotation", msg))
            report("rotation", True, "COM12 open")

            if not he_tube_settings(config)["enabled"]:
                report("he_home", True, "He tube disabled in setup")
            else:
                progress(
                    "he_home",
                    "Home both: G28 X R0 — waiting until complete, then G28 Y R0",
                )
                startup_home_and_apply(
                    motor,
                    None,
                    config=config,
                    on_status=lambda msg: progress("he_home", msg),
                )
                report("he_home", True, "Home both OK, then 2 cm")
        except Exception as exc:
            # If connect failed, both rows fail; if home failed after connect, rotation stays OK.
            if motor is None or not getattr(motor, "connected", False):
                report("rotation", False, str(exc))
                report("he_home", False, "blocked — COM12 not connected")
            else:
                report("he_home", False, str(exc))
        finally:
            connected = motor is not None and getattr(motor, "connected", False)
            if connected:
                progress("rot_home", "Homing rotation on the red line…")
                try:
                    ok, detail, angle = _home_rotation_now(
                        motor,
                        config,
                        lambda msg: progress("rot_home", msg),
                    )
                except Exception as exc:
                    ok, detail, angle = False, str(exc), None
                if ok:
                    _ROTATION_HOMED = True
                    _CHECKLIST_ROTATION_DEG = angle
                report("rot_home", bool(ok), detail)
            else:
                report("rot_home", False, "blocked — COM12 not connected")
            if motor is not None:
                try:
                    motor.close()
                except Exception:
                    pass

    def isg_worker():
        if not isg_on:
            return
        ctrl = None
        try:
            from difra.hardware.isg250 import ISG250Controller

            progress("isg250", "Connecting FTDI ISG-250…")
            ctrl = ISG250Controller(
                config=config,
                on_status=lambda msg: progress("isg250", msg),
            )
            ctrl.connect()
            if not getattr(ctrl, "connected", False):
                report("isg250", False, "not connected")
            else:
                report("isg250", True)
        except Exception as exc:
            report("isg250", False, str(exc))
        finally:
            if ctrl is not None:
                try:
                    ctrl.close()
                except Exception:
                    pass

    for target, name in (
        (stage_path_worker, "preflight-stage"),
        (beamstop_worker, "preflight-beamstop"),
        (rotation_worker, "preflight-rotation"),
        (isg_worker, "preflight-isg"),
    ):
        threading.Thread(target=target, name=name, daemon=True).start()

    if app is not None:
        app.processEvents()
    loop.exec_()

    try:
        dlg.close()
    except Exception:
        pass

    decision = state["decision"] or "stop"
    _PREFLIGHT_RESULT = decision
    logger.info("Hardware preflight finished: %s", decision)
    return decision
