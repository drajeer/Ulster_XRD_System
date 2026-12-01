# zone_measurements/logic/stage_control_mixin.py

import json
import logging
import os
import socket
import threading
import time
import uuid
from typing import Dict, List, Optional, Tuple

from PyQt5.QtCore import Qt

from difra.gui.main_window_ext.zone_measurements.logic.stage_manual_motion_mixin import (
    StageManualMotionMixin,
)

class StageControlMixin(StageManualMotionMixin):
    _PIXET_DETECTOR_TYPES = {"Pixet", "PixetLegacy", "PixetSidecar"}

    def _append_hw_log(self, message: str) -> None:
        try:
            self._append_measurement_log(f"[HW] {message}")
        except Exception:
            import logging
            logging.getLogger(__name__).debug(
                "Suppressed exception in stage_control_mixin.py",
                exc_info=True,
            )

    def _close_startup_dialog(self) -> None:
        dlg = getattr(self, "_startup_dialog", None)
        self._startup_dialog = None
        self._startup_checklist_active = False
        self._startup_expected_keys = []
        if dlg is None:
            return
        try:
            dlg.close()
        except Exception:
            pass

    def _show_startup_dialog(self):
        """Create or reuse the big-bold connection checklist popup."""
        from difra.gui.main_window_ext.technical.startup_connection_dialog import (
            STARTUP_STEPS,
            StartupConnectionDialog,
        )

        dlg = getattr(self, "_startup_dialog", None)
        if dlg is None:
            dlg = StartupConnectionDialog(self)
            dlg.continue_requested.connect(self._on_startup_continue)
            dlg.stop_requested.connect(self._on_startup_stop)
            dlg.acknowledged.connect(self._close_startup_dialog)
            dlg.set_finish_hook(self._finish_startup_checklist_ui)
            self._startup_dialog = dlg
        for key, _title in STARTUP_STEPS:
            dlg.set_pending(key)
        dlg.show_running()
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()
        return dlg

    def _begin_startup_checklist(self, *, stage_ok: bool, det_ok: bool) -> None:
        """Show checklist and start peripheral checks; gate 'startup complete'."""
        from difra.hardware.isg250 import settings_from_config
        from difra.gui.main_window_ext.technical.startup_connection_preflight import (
            preflight_already_done,
            preflight_result,
        )

        if getattr(self, "_startup_checklist_active", False):
            return

        # Preflight already showed the big popup before Welcome — reopen devices
        # quietly here, and only pop the dialog again if stage/detectors failed.
        if preflight_already_done() and stage_ok and det_ok:
            self._append_hw_log(
                "Preflight was %s — reconnecting devices without second popup"
                % (preflight_result() or "ok")
            )
            self._apply_readiness_to_controls(False)
            self._finalize_startup_success(
                continued=(preflight_result() == "continue")
            )
            self._start_beamstop_init()
            self._start_rotation_init()
            self._start_stage_start_move()
            self._start_isg250_init()
            return

        self._startup_checklist_active = True
        self._startup_finalize_done = False
        dlg = self._show_startup_dialog()
        if stage_ok:
            dlg.set_ok("xy_stage")
        else:
            dlg.set_fail("xy_stage", "motion initialize failed")
        if det_ok:
            dlg.set_ok("detectors")
        else:
            dlg.set_fail("detectors", "detector initialize failed")

        if not (stage_ok and det_ok):
            for key in ("beamstop", "rotation", "he_home", "isg250"):
                dlg.set_skipped(key, "blocked — stage/detector not ready")
            self._startup_expected_keys = ["xy_stage", "detectors"]
            self._finish_startup_checklist_ui()
            return

        expected = ["xy_stage", "detectors", "beamstop", "rotation", "he_home"]
        isg_on = bool(settings_from_config(getattr(self, "config", None))["enabled"])
        if isg_on:
            expected.append("isg250")
        else:
            dlg.set_skipped("isg250", "disabled in config")
        self._startup_expected_keys = expected
        # Measurement stays off until checklist finishes or user Continues.
        self._apply_readiness_to_controls(False)
        self._start_beamstop_init()
        self._start_rotation_init()
        self._start_stage_start_move()
        self._start_isg250_init()

    def _report_startup_check(self, key: str, ok: bool, detail: str = "") -> None:
        """Thread-safe update for one checklist row; settles UI when all done."""
        if not getattr(self, "_startup_checklist_active", False):
            return
        dlg = getattr(self, "_startup_dialog", None)
        if dlg is None:
            return
        # Queued signal — safe from worker threads (QTimer.singleShot is not).
        dlg.bridge.report.emit(str(key), bool(ok), str(detail or ""))

    def _report_startup_progress(self, key: str, message: str) -> None:
        """Live 'what is happening' text under a pending row."""
        if not getattr(self, "_startup_checklist_active", False):
            return
        dlg = getattr(self, "_startup_dialog", None)
        if dlg is None:
            return
        dlg.bridge.progress.emit(str(key), str(message or ""))
        logging.info("Startup check [%s]: %s", key, message)

    def _finish_startup_checklist_ui(self) -> None:
        dlg = getattr(self, "_startup_dialog", None)
        if dlg is None or getattr(self, "_startup_finalize_done", False):
            return
        expected = list(getattr(self, "_startup_expected_keys", []) or [])
        if not expected:
            return
        results = dlg.results()
        for key in expected:
            state = results.get(key)
            if state is None or state == "pending":
                return

        from difra.gui.main_window_ext.technical.startup_connection_dialog import (
            STARTUP_STEPS,
        )

        titles = dict(STARTUP_STEPS)
        failed = [
            titles.get(k, k)
            for k in expected
            if results.get(k) == "fail"
        ]
        if not failed:
            dlg.show_success()
            self._finalize_startup_success(continued=False)
            return
        dlg.show_failure(failed)
        self._append_hw_log(
            "Startup checks failed: %s — Continue or Stop in the popup" % ", ".join(failed)
        )

    def _finalize_startup_success(self, *, continued: bool) -> None:
        if getattr(self, "_startup_finalize_done", False):
            return
        self._startup_finalize_done = True
        self._startup_checklist_active = False
        self.hardware_initialized = True
        self.initializeBtn.setText("Deinitialize Hardware")
        self._apply_readiness_to_controls(True)
        view = getattr(self, "detector_view", None)
        stack = getattr(self, "left_view_stack", None)
        if view is not None and (stack is None or stack.currentWidget() is view):
            try:
                view.start_live()
            except Exception as exc:
                logging.debug("Live view start after startup: %s", exc)
        try:
            self.refresh_detector_tabs_for_mode_switch()
        except Exception as exc:
            logging.debug("Detector tab refresh after startup: %s", exc)
        if hasattr(self, "hardware_state_changed"):
            self.hardware_state_changed.emit(True)
        if continued:
            self._append_hw_log("Initialization complete (continued despite failures)")
        else:
            self._append_hw_log("Initialization complete")
        self.update_xy_pos()

    def _on_startup_continue(self) -> None:
        self._append_hw_log("User continued startup despite failed checks")
        self._finalize_startup_success(continued=True)
        self._startup_dialog = None

    def _on_startup_stop(self) -> None:
        self._append_hw_log("User stopped startup after failed checks")
        dlg = getattr(self, "_startup_dialog", None)
        self._startup_dialog = None
        self._startup_checklist_active = False
        self._startup_finalize_done = True
        if dlg is not None:
            try:
                dlg._decision_emitted = True
                dlg.close()
            except Exception:
                pass
        # Stage/detectors may already be open even if hardware_initialized is still False.
        try:
            self._deinitialize_hardware_now()
        except Exception:
            logging.exception("Deinitialize after startup Stop failed")

    @staticmethod
    def _active_detector_configs(config: Dict) -> List[Dict]:
        cfg = config or {}
        detectors = list(cfg.get("detectors", []) or [])
        dev_mode = bool(cfg.get("DEV", False))
        selected_ids = (
            cfg.get("dev_active_detectors", [])
            if dev_mode
            else cfg.get("active_detectors", [])
        )
        return [det for det in detectors if det.get("id") in selected_ids]

    @classmethod
    def _is_sidecar_required_for_config(cls, config: Dict) -> bool:
        for det in cls._active_detector_configs(config):
            det_type = str(det.get("type", "")).strip()
            if det_type in cls._PIXET_DETECTOR_TYPES:
                return True
        return False

    @classmethod
    def _resolve_sidecar_endpoint_for_config(
        cls, config: Dict, env: Optional[Dict[str, str]] = None
    ) -> Tuple[str, int]:
        env_vars = env if env is not None else os.environ

        host_env = str(env_vars.get("PIXET_SIDECAR_HOST", "")).strip()
        port_env_raw = str(env_vars.get("PIXET_SIDECAR_PORT", "")).strip()
        try:
            port_env = int(port_env_raw) if port_env_raw else 0
        except Exception:
            port_env = 0

        if host_env and port_env > 0:
            return host_env, port_env

        for det in cls._active_detector_configs(config):
            det_type = str(det.get("type", "")).strip()
            if det_type not in cls._PIXET_DETECTOR_TYPES:
                continue
            sidecar_cfg = det.get("pixet_sidecar", {}) or {}
            host_cfg = str(
                sidecar_cfg.get("host", det.get("sidecar_host", ""))
            ).strip()
            port_cfg_raw = str(
                sidecar_cfg.get("port", det.get("sidecar_port", ""))
            ).strip()
            try:
                port_cfg = int(port_cfg_raw) if port_cfg_raw else 0
            except Exception:
                port_cfg = 0

            host = host_env or host_cfg or "127.0.0.1"
            port = port_env if port_env > 0 else (port_cfg if port_cfg > 0 else 51001)
            return host, port

        host = host_env or "127.0.0.1"
        port = port_env if port_env > 0 else 51001
        return host, port

    @staticmethod
    def _probe_sidecar_endpoint(
        host: str, port: int, timeout_s: float = 0.35
    ) -> Tuple[bool, str, float]:
        start = time.perf_counter()
        req = {
            "id": f"gui-heartbeat-{uuid.uuid4().hex[:8]}",
            "cmd": "ping",
            "args": {},
        }
        payload = (json.dumps(req, ensure_ascii=True) + "\n").encode("utf-8")
        try:
            with socket.create_connection((host, int(port)), timeout=timeout_s) as sock:
                sock.settimeout(timeout_s)
                sock.sendall(payload)
                response_bytes = b""
                while b"\n" not in response_bytes:
                    chunk = sock.recv(4096)
                    if not chunk:
                        elapsed = (time.perf_counter() - start) * 1000.0
                        return False, "connection closed by sidecar", elapsed
                    response_bytes += chunk
            line = response_bytes.split(b"\n", 1)[0]
            response = json.loads(line.decode("utf-8"))
            if not bool(response.get("ok", False)):
                elapsed = (time.perf_counter() - start) * 1000.0
                return False, str(response.get("error", "sidecar ping failed")), elapsed
            result = response.get("result", {}) or {}
            status = str(result.get("status", "")).strip().lower()
            elapsed = (time.perf_counter() - start) * 1000.0
            if status != "ok":
                return False, f"unexpected ping status: {status or 'missing'}", elapsed
            return True, "ok", elapsed
        except Exception as exc:
            elapsed = (time.perf_counter() - start) * 1000.0
            return False, str(exc), elapsed

    def _set_sidecar_indicator(
        self,
        *,
        required: bool,
        alive: bool,
        host: str,
        port: int,
        latency_ms: Optional[float],
        error: str = "",
    ) -> None:
        if not hasattr(self, "sidecarIndicator") or not hasattr(self, "sidecarStatusLabel"):
            return

        if not required:
            self.sidecarIndicator.setStyleSheet(
                "background-color: gray; border-radius: 8px;"
            )
            self.sidecarStatusLabel.setText("N/A (no PIXET sidecar detector active)")
            return

        endpoint = f"{host}:{port}"
        if alive:
            self.sidecarIndicator.setStyleSheet(
                "background-color: green; border-radius: 8px;"
            )
            hb = f"{latency_ms:.0f}ms" if latency_ms is not None else "n/a"
            self.sidecarStatusLabel.setText(f"ACTIVE {endpoint} | hb {hb}")
            return

        self.sidecarIndicator.setStyleSheet(
            "background-color: red; border-radius: 8px;"
        )
        err = error.strip() or "heartbeat failed"
        self.sidecarStatusLabel.setText(f"DOWN {endpoint} | {err}")

    def _set_sidecar_lock_state(self, locked: bool, reason: str = "") -> None:
        previous = bool(getattr(self, "_sidecar_locked", False))
        self._sidecar_locked = bool(locked)
        self._sidecar_lock_reason = str(reason or "")
        if previous == self._sidecar_locked:
            return

        if self._sidecar_locked:
            self._append_hw_log(
                f"A2K sidecar heartbeat lost; measurement controls locked ({self._sidecar_lock_reason or 'unknown'})"
            )
            if hasattr(self, "hardware_state_changed"):
                self.hardware_state_changed.emit(False)
        else:
            self._append_hw_log("A2K sidecar heartbeat restored")
            if hasattr(self, "hardware_state_changed") and getattr(
                self, "hardware_initialized", False
            ):
                self.hardware_state_changed.emit(True)

    def refresh_sidecar_status(self, show_message: bool = False) -> bool:
        required = self._is_sidecar_required_for_config(getattr(self, "config", {}))
        host, port = self._resolve_sidecar_endpoint_for_config(
            getattr(self, "config", {})
        )

        if not required:
            self._set_sidecar_indicator(
                required=False,
                alive=True,
                host=host,
                port=port,
                latency_ms=None,
                error="",
            )
            self._set_sidecar_lock_state(False, "")
            self._sidecar_alive = True
            return True

        previous_alive = bool(getattr(self, "_sidecar_alive", False))
        was_locked = bool(getattr(self, "_sidecar_locked", False))
        alive, error, latency_ms = self._probe_sidecar_endpoint(host, port)
        self._sidecar_alive = bool(alive)
        self._set_sidecar_indicator(
            required=True,
            alive=alive,
            host=host,
            port=port,
            latency_ms=latency_ms,
            error=error,
        )
        if alive:
            self._set_sidecar_lock_state(False, "")
            if was_locked and hasattr(self, "_apply_readiness_to_controls"):
                self._apply_readiness_to_controls(bool(getattr(self, "hardware_initialized", False)))
            return True

        self._set_sidecar_lock_state(True, error)
        if (not was_locked) and hasattr(self, "_apply_readiness_to_controls"):
            self._apply_readiness_to_controls(False)

        should_warn = bool(show_message) or (
            bool(getattr(self, "hardware_initialized", False)) and previous_alive
        )
        if should_warn:
            try:
                from PyQt5.QtWidgets import QMessageBox

                QMessageBox.warning(
                    self,
                    "A2K Sidecar Disconnected",
                    f"Detector sidecar heartbeat failed at {host}:{port}.\n\n"
                    f"Reason: {error}\n\n"
                    "Measurement controls are locked until sidecar is active again.",
                )
            except Exception:
                import logging
                logging.getLogger(__name__).debug(
                    "Suppressed exception in stage_control_mixin.py",
                    exc_info=True,
                )
        return False

    @staticmethod
    def _detector_protocol_from_class(controller_class_name: str) -> str:
        if controller_class_name == "PixetSidecarDetectorController":
            return "legacy-sidecar"
        if controller_class_name == "PixetLegacyDetectorController":
            return "legacy-direct"
        if controller_class_name == "PixetDetectorController":
            return "ctypes-direct"
        if controller_class_name == "DummyDetectorController":
            return "demo"
        return "direct"

    @staticmethod
    def _stage_protocol_from_class(controller_class_name: str) -> str:
        if controller_class_name == "XYStageLibController":
            return "ctypes-dll"
        if controller_class_name == "MarlinStageController":
            return "serial"
        if controller_class_name == "DummyStageController":
            return "demo"
        return "direct"

    def _log_hardware_init_details(self, client, stage_ok: bool, det_ok: bool, source: str) -> None:
        backend_mode = str(getattr(client, "last_backend", "grpc")).strip() or "grpc"
        detector_backend = str(os.environ.get("DETECTOR_BACKEND", "")).strip() or "unset"

        stage_controller = getattr(client, "stage_controller", None)
        if stage_controller is not None:
            stage_cls = stage_controller.__class__.__name__
            stage_protocol = self._stage_protocol_from_class(stage_cls)
        elif backend_mode == "grpc" and stage_ok:
            stage_cls = "GrpcMotionProxy"
            stage_protocol = "grpc"
        else:
            stage_cls = "None"
            stage_protocol = "direct"
        stage_cfg = self._selected_stage_config()
        stage_type = stage_cfg.get("type", "unknown")
        stage_alias = stage_cfg.get("alias", "unknown")

        logging.info(
            "Hardware init (%s): stage_ok=%s detector_ok=%s backend=%s stage_alias=%s stage_type=%s stage_class=%s stage_protocol=%s detector_backend=%s",
            source,
            stage_ok,
            det_ok,
            backend_mode,
            stage_alias,
            stage_type,
            stage_cls,
            stage_protocol,
            detector_backend,
        )
        self._append_hw_log(
            f"Stage {stage_alias}: {stage_type} via {stage_protocol} ({stage_cls})"
        )

        detector_cfg_by_alias = {
            str(det.get("alias", "")): det for det in self.config.get("detectors", [])
        }
        for alias, controller in (getattr(client, "detector_controllers", {}) or {}).items():
            cls_name = controller.__class__.__name__
            det_protocol = self._detector_protocol_from_class(cls_name)
            det_cfg = detector_cfg_by_alias.get(str(alias), {})
            det_type = det_cfg.get("type", "unknown")
            det_id = det_cfg.get("id", "unknown")
            logging.info(
                "Detector active (%s): alias=%s id=%s type=%s class=%s protocol=%s backend=%s",
                source,
                alias,
                det_id,
                det_type,
                cls_name,
                det_protocol,
                detector_backend,
            )
            self._append_hw_log(
                f"Detector {alias}: {det_type} via {det_protocol} ({cls_name})"
            )

    def _ensure_hardware_client(self):
        if getattr(self, "hardware_client", None) is None:
            from difra.hardware.hardware_client import create_hardware_client

            self.hardware_client = create_hardware_client(self.config)
        return self.hardware_client

    def _selected_stage_config(self) -> Dict:
        cfg = self.config if hasattr(self, "config") and self.config else {}
        stages = cfg.get("translation_stages", [])
        selected_ids = (
            cfg.get("dev_active_stages", [])
            if cfg.get("DEV", False)
            else cfg.get("active_translation_stages", [])
        )
        for stage in stages:
            if stage.get("id") in selected_ids:
                return stage
        return stages[0] if stages else {}

    def _get_stage_limits(self) -> Optional[Dict[str, Tuple[float, float]]]:
        if hasattr(self, "stage_controller") and self.stage_controller is not None:
            try:
                if hasattr(self.stage_controller, "get_limits"):
                    return self.stage_controller.get_limits()
            except Exception:
                import logging
                logging.getLogger(__name__).debug(
                    "Suppressed exception in stage_control_mixin.py",
                    exc_info=True,
                )

        stage_cfg = self._selected_stage_config()
        limits_cfg = stage_cfg.get("settings", {}).get("limits_mm", {})
        try:
            x_limits = limits_cfg.get("x", [-14.0, 14.0])
            y_limits = limits_cfg.get("y", [-14.0, 14.0])
            return {
                "x": (float(x_limits[0]), float(x_limits[1])),
                "y": (float(y_limits[0]), float(y_limits[1])),
            }
        except Exception:
            return None

    def _get_home_load_positions(self) -> Dict[str, Tuple[float, float]]:
        defaults = {"home": (9.25, 6.0), "load": (-13.9, -6.0)}
        if hasattr(self, "stage_controller") and self.stage_controller is not None:
            try:
                if hasattr(self.stage_controller, "get_home_load_positions"):
                    return self.stage_controller.get_home_load_positions()
            except Exception:
                import logging
                logging.getLogger(__name__).debug(
                    "Suppressed exception in stage_control_mixin.py",
                    exc_info=True,
                )

        stage_cfg = self._selected_stage_config()
        settings = stage_cfg.get("settings", {})

        def _parse_pair(value, fallback):
            if isinstance(value, (list, tuple)) and len(value) == 2:
                return (float(value[0]), float(value[1]))
            return fallback

        return {
            "home": _parse_pair(settings.get("home"), defaults["home"]),
            "load": _parse_pair(settings.get("load"), defaults["load"]),
        }

    def _apply_readiness_to_controls(self, hardware_ok: bool) -> None:
        sidecar_ok = not bool(getattr(self, "_sidecar_locked", False))
        effective_ok = bool(hardware_ok and sidecar_ok)
        move_ready = hardware_ok
        home_ready = hardware_ok
        exposure_ready = hardware_ok

        try:
            readiness = self._ensure_hardware_client().get_command_readiness()
            move_ready = readiness.get(("Motion", "MoveTo"), None)
            move_ready = move_ready.ready if move_ready is not None else hardware_ok
            home_ready = readiness.get(("Motion", "Home"), None)
            home_ready = home_ready.ready if home_ready is not None else hardware_ok
            exposure_ready = readiness.get(("Acquisition", "StartExposure"), None)
            exposure_ready = (
                exposure_ready.ready if exposure_ready is not None else hardware_ok
            )
        except Exception as exc:
            logging.debug("Failed to fetch command readiness: %s", exc)

        self.start_btn.setEnabled(effective_ok and exposure_ready and move_ready)
        self.pause_btn.setEnabled(False)
        self.stop_btn.setEnabled(False)
        if hasattr(self, "skip_btn") and self.skip_btn is not None:
            self.skip_btn.setEnabled(False)
        self.xPosSpin.setEnabled(effective_ok and move_ready)
        self.yPosSpin.setEnabled(effective_ok and move_ready)
        self.gotoBtn.setEnabled(effective_ok and move_ready)
        if hasattr(self, "homeBtn"):
            self.homeBtn.setEnabled(effective_ok and home_ready)
        if hasattr(self, "loadPosBtn"):
            self.loadPosBtn.setEnabled(effective_ok and move_ready)

    def sync_hardware_state_from_backend(self) -> None:
        """Mirror backend initialization state in UI if stack is already running."""
        self.refresh_sidecar_status(show_message=False)
        try:
            client = self._ensure_hardware_client()
            readiness = client.get_command_readiness()
        except Exception as exc:
            logging.debug("Backend state sync skipped: %s", exc)
            return

        motion_item = readiness.get(("DeviceInitialization", "InitializeMotion"))
        detector_item = readiness.get(("DeviceInitialization", "InitializeDetector"))
        stage_initialized = bool(motion_item is not None and not motion_item.ready)
        detector_initialized = bool(detector_item is not None and not detector_item.ready)
        hardware_ok = bool(stage_initialized and detector_initialized)

        self._apply_readiness_to_controls(hardware_ok)
        if not hardware_ok:
            return

        self.hardware_controller = client.hardware_controller
        self.stage_controller = client.stage_controller
        self.detector_controller = client.detector_controllers
        self.xyStageIndicator.setStyleSheet("background-color: green; border-radius: 10px;")
        self.cameraIndicator.setStyleSheet("background-color: green; border-radius: 10px;")
        self.initializeBtn.setText("Deinitialize Hardware")
        self._log_hardware_init_details(
            client,
            stage_ok=stage_initialized,
            det_ok=detector_initialized,
            source="sync",
        )
        if not getattr(self, "hardware_initialized", False):
            # Gate full "ready" on peripheral checklist (or Continue).
            self._begin_startup_checklist(stage_ok=True, det_ok=True)
        else:
            self.update_xy_pos()

    def _auto_initialize_hardware(self):
        """Open stage, detectors, and the beamstop once the window is up."""
        if getattr(self, "_hw_init_running", False):
            from PyQt5.QtCore import QTimer
            QTimer.singleShot(1000, self._auto_initialize_hardware)
            return
        if getattr(self, "hardware_initialized", False):
            return
        if not self.refresh_sidecar_status(show_message=False):
            attempts = int(getattr(self, "_auto_init_attempts", 0)) + 1
            self._auto_init_attempts = attempts
            if attempts < 15:
                from PyQt5.QtCore import QTimer
                QTimer.singleShot(1000, self._auto_initialize_hardware)
                return
            self._append_hw_log("Auto-initialize stopped: sidecar was not ready")
            return
        self._append_hw_log("Auto-initializing hardware…")
        self.toggle_hardware()

    def _start_rotation_init(self):
        if getattr(self, "_rotation_init_started", False):
            return
        panel = getattr(self, "transmission_map_window", None)
        if panel is None or not hasattr(panel, "connect_motor"):
            self._rotation_init_started = True
            self._report_startup_check(
                "rotation", False, "transmission map / motor panel missing"
            )
            self._report_startup_check(
                "he_home", False, "blocked — rotation panel missing"
            )
            return
        self._rotation_init_started = True
        self._append_hw_log("Connecting rotation…")
        self._report_startup_progress("rotation", "Connecting COM12…")
        self._report_startup_progress("he_home", "Waiting for COM12…")
        threading.Thread(target=self._rotation_init_worker, daemon=True).start()

    def _start_isg250_init(self):
        """Connect ISG250 (shutter + power) once per launch; close IuS_Control first."""
        if getattr(self, "_isg250_init_started", False):
            return
        from difra.hardware.isg250 import settings_from_config

        if not settings_from_config(getattr(self, "config", None))["enabled"]:
            # Checklist already marks ISG as skipped when disabled.
            return
        self._isg250_init_started = True
        self._append_hw_log("Connecting ISG250 (close IuS_Control if open)…")
        self._report_startup_progress(
            "isg250", "Connecting FTDI ISG-250 (close IuS_Control if open)…"
        )
        threading.Thread(target=self._isg250_init_worker, name="isg250-init", daemon=True).start()

    def _isg250_init_worker(self):
        """Connect on a worker thread; enable buttons on the GUI thread."""
        from difra.hardware.isg250 import ISG250Controller
        from PyQt5.QtCore import QTimer

        error = None
        try:
            ctrl = ISG250Controller(
                config=getattr(self, "config", None),
                on_status=self._append_hw_log,
            )
            ctrl.connect()
            self.isg250 = ctrl
        except Exception as exc:
            self._isg250_init_started = False
            self.isg250 = None
            error = str(exc)
        # Our PyQt5 has no singleShot(msec, QObject, slot). Store result and
        # queue a bound method (runs on the GUI thread for MainWindow).
        self._isg250_init_error = error
        QTimer.singleShot(0, self._on_isg250_init_done)

    def _on_isg250_init_done(self):
        from PyQt5.QtCore import QTimer

        error = getattr(self, "_isg250_init_error", None)
        self._isg250_init_error = None
        if not hasattr(self, "_set_isg250_controls_enabled"):
            self._append_hw_log("ISG250: UI controls missing")
            self._report_startup_check("isg250", False, "UI controls missing")
            return
        if error:
            self._set_isg250_controls_enabled(False)
            self._append_hw_log("ISG250 connect failed: %s" % error)
            self._report_startup_check("isg250", False, error)
            return
        if getattr(self, "isg250", None) is None or not self.isg250.connected:
            self._set_isg250_controls_enabled(False)
            self._append_hw_log("ISG250 connect failed: not connected")
            self._report_startup_check("isg250", False, "not connected")
            return
        self._set_isg250_controls_enabled(True)
        if getattr(self, "_isg250_poll", None) is None:
            self._isg250_poll = QTimer(self)
            self._isg250_poll.timeout.connect(self._poll_isg250)
        self._isg250_poll.start(200)
        self._append_hw_log("ISG250 ready")
        self._report_startup_check("isg250", True)

    def _start_stage_start_move(self):
        """Once per launch, move the stage to stage_start_mm from the setup (default X 1, Y -6)."""
        if getattr(self, "_stage_start_move_done", False):
            return
        self._stage_start_move_done = True
        from difra.gui.main_window_ext.technical.distance_settings import stage_start

        x_mm, y_mm = stage_start(getattr(self, "config", None))
        self._append_hw_log("Moving stage to start position X=%.3f Y=%.3f" % (x_mm, y_mm))

        panel = getattr(self, "transmission_map_window", None)

        def report(text):
            # Worker thread: the map panel queues log lines for the GUI thread.
            if panel is not None:
                panel._set_status("[HW] " + text)

        def worker():
            from difra.gui.main_window_ext.technical.map_stage import move_xy

            try:
                move_xy(self, x_mm, y_mm)
                report("Stage at start position X=%.3f Y=%.3f" % (x_mm, y_mm))
            except Exception as exc:
                report("Stage start move failed: %s" % exc)

        threading.Thread(target=worker, name="stage-start-move", daemon=True).start()

    def _rotation_init_worker(self):
        panel = getattr(self, "transmission_map_window", None)
        try:
            self._report_startup_progress("rotation", "Connecting COM12…")
            panel.connect_motor(
                on_status=lambda msg: self._report_startup_progress("rotation", msg)
            )
            motor = panel.motor
            self._append_hw_log(
                "Rotation connected on %s (sends %g mA, %g deg/s, %g deg/s2 with each move)"
                % (motor.port, motor.current_ma, motor.speed, motor.accel)
            )
            self._report_startup_check("rotation", True, "on %s" % motor.port)
            # Checklist already ran Home both once. Do not home again.
            try:
                from difra.gui.main_window_ext.technical.he_tube_stage import (
                    he_tube_settings,
                    startup_home_and_apply,
                )
                from difra.gui.main_window_ext.technical.startup_connection_preflight import (
                    preflight_result,
                )

                if not he_tube_settings(getattr(self, "config", None))["enabled"]:
                    panel._he_tube_ready = False
                    self._report_startup_check("he_home", True, "disabled in setup")
                elif preflight_result() == "ok":
                    parked = he_tube_settings(getattr(self, "config", None))
                    panel._he_tube_pos = {
                        "X": parked["he_out_x_mm"],
                        "Y": parked["he_out_y_mm"],
                    }
                    panel._he_tube_ready = True
                    self._append_hw_log(
                        "Home both already finished on the checklist (G28 X R0, then G28 Y R0). Not homing again."
                    )
                    self._report_startup_check(
                        "he_home", True, "Home both already done (X=Y=0)"
                    )
                else:
                    self._append_hw_log(
                        "Home both: G28 X R0, wait for ok, then G28 Y R0, wait for ok"
                    )
                    self._report_startup_progress(
                        "he_home",
                        "Home both: G28 X R0, wait for ok, then G28 Y R0",
                    )
                    pos = startup_home_and_apply(
                        motor,
                        None,
                        config=getattr(self, "config", None),
                        on_status=lambda msg: self._report_startup_progress(
                            "he_home", msg
                        ),
                    )
                    panel._he_tube_pos = pos or {"X": 0.0, "Y": 0.0}
                    panel._he_tube_ready = True
                    self._append_hw_log("Home both OK (X=Y=0)")
                    self._report_startup_check(
                        "he_home", True, "Home both OK on %s" % motor.port
                    )
            except Exception as exc:
                panel._he_tube_ready = False
                self._append_hw_log("He tube startup failed: %s" % exc)
                self._report_startup_check("he_home", False, str(exc))
            try:
                # The checklist's connect lines leave Z at 600 mA; apply degree_motor.current_ma
                # now so the board (and this report) match before the first move.
                motor.send_wait("M906 %s%d" % (motor.axis, int(round(motor.current_ma))), timeout_s=5.0)
            except Exception as exc:
                self._append_hw_log("Rotation current not applied at connect: %s" % exc)
            try:
                reply = motor.read_settings()
                self._append_hw_log(
                    "Rotation board reports: %s" % motor.summarize_settings(reply)
                )
            except Exception as exc:
                self._append_hw_log("Rotation board settings not read: %s" % exc)
            from difra.gui.main_window_ext.technical.startup_connection_preflight import (
                checklist_rotation_deg,
                rotation_homed_on_checklist,
            )

            if rotation_homed_on_checklist():
                # Checklist homed on the red line, then turned AgBh to the detector.
                panel.rotation_deg = checklist_rotation_deg()
                self._append_hw_log(
                    "Rotation homed on the checklist, then moved to AgBh (%.1f deg)"
                    % float(panel.rotation_deg)
                )
            else:
                panel._pending_startup_home = True
                self._append_hw_log("Rotation home starting")
        except Exception as exc:
            self._rotation_init_started = False
            self._append_hw_log("Rotation connect failed: %s" % exc)
            self._report_startup_check("rotation", False, str(exc))
            self._report_startup_check(
                "he_home", False, "blocked — COM12 not connected"
            )

    def _start_beamstop_init(self):
        if getattr(self, "_beamstop_init_started", False):
            return
        self._beamstop_init_started = True
        self._append_hw_log("Initializing beamstop on COM6…")
        self._report_startup_progress("beamstop", "Opening COM6, moving to OUT…")
        view = getattr(self, "detector_view", None)
        if view is not None:
            view.beamstop_label.setText("opening…")
            view.beamstop_box.setEnabled(False)
        threading.Thread(
            target=self._beamstop_init_worker,
            name="beamstop-init",
            daemon=True,
        ).start()

    def _beamstop_init_worker(self):
        from difra.gui.main_window_ext.technical.map_stage import (
            BEAMSTOP_OUT_DEG,
            beamstop_move,
        )

        view = getattr(self, "detector_view", None)
        try:
            moved = beamstop_move(
                BEAMSTOP_OUT_DEG,
                on_status=lambda msg: self._report_startup_progress("beamstop", msg),
            )
            if view is not None:
                view._pending_beamstop = (True, False, moved, None)
            self._report_startup_check(
                "beamstop", True, "OUT %d°" % int(moved)
            )
        except Exception as exc:
            logging.exception("Beamstop init failed")
            if view is not None:
                view._pending_beamstop = (False, False, 0, str(exc))
            self._report_startup_check("beamstop", False, str(exc))

    def toggle_hardware(self):
        """
        Toggle hardware initialization state and keep GUI routed through a dual-path
        hardware client (gRPC primary, direct fallback).
        """
        if getattr(self, "_startup_checklist_active", False):
            # Button during checklist acts as Stop.
            self._on_startup_stop()
            return
        if not getattr(self, "hardware_initialized", False):
            if getattr(self, "_hw_init_running", False):
                return
            self._hw_init_running = True
            try:
                self._initialize_hardware_now()
            finally:
                self._hw_init_running = False
        else:
            self._deinitialize_hardware_now()

    def _initialize_hardware_now(self):
        from PyQt5.QtWidgets import QMessageBox

        if not self.refresh_sidecar_status(show_message=True):
            self._append_hw_log("Initialize blocked: A2K sidecar heartbeat unavailable")
            return

        try:
            client = self._ensure_hardware_client()
            self._append_hw_log("Initializing hardware...")
            res_xystage = client.initialize_motion()
            res_det = client.initialize_detector()
        except Exception as exc:
            logging.exception("Hardware initialization failed")
            self._append_hw_log(f"Initialization failed: {exc}")
            QMessageBox.warning(
                self,
                "Hardware Initialization Failed",
                f"Could not initialize hardware:\n{exc}",
            )
            return

        self.hardware_controller = client.hardware_controller
        self.stage_controller = client.stage_controller
        self.detector_controller = client.detector_controllers

        self.xyStageIndicator.setStyleSheet(
            "background-color: green; border-radius: 10px;"
            if res_xystage
            else "background-color: red; border-radius: 10px;"
        )
        self.cameraIndicator.setStyleSheet(
            "background-color: green; border-radius: 10px;"
            if res_det
            else "background-color: red; border-radius: 10px;"
        )

        ok = bool(res_xystage and res_det)
        self._apply_readiness_to_controls(ok)
        self._log_hardware_init_details(
            client,
            stage_ok=res_xystage,
            det_ok=res_det,
            source="user-init",
        )

        if ok:
            self.initializeBtn.setText("Initializing…")
            self._begin_startup_checklist(stage_ok=True, det_ok=True)
        else:
            self._append_hw_log("Initialization incomplete (stage/detector failed)")
            self._begin_startup_checklist(stage_ok=bool(res_xystage), det_ok=bool(res_det))

    def _deinitialize_hardware_now(self):
        self._close_startup_dialog()
        try:
            self._append_hw_log("Deinitializing hardware...")
            self._ensure_hardware_client().deinitialize()
        except Exception as exc:
            logging.warning("Error deinitializing hardware: %s", exc)
            self._append_hw_log(f"Deinitialize warning: {exc}")

        self.clear_detector_param_tabs()
        self.xyStageIndicator.setStyleSheet(
            "background-color: gray; border-radius: 10px;"
        )
        self.cameraIndicator.setStyleSheet(
            "background-color: gray; border-radius: 10px;"
        )
        self.start_btn.setEnabled(False)
        self.pause_btn.setEnabled(False)
        self.stop_btn.setEnabled(False)
        if hasattr(self, "skip_btn") and self.skip_btn is not None:
            self.skip_btn.setEnabled(False)
        self.xPosSpin.setEnabled(False)
        self.yPosSpin.setEnabled(False)
        self.gotoBtn.setEnabled(False)
        if hasattr(self, "homeBtn"):
            self.homeBtn.setEnabled(False)
        if hasattr(self, "loadPosBtn"):
            self.loadPosBtn.setEnabled(False)
        self.initializeBtn.setText("Initialize Hardware")
        self.hardware_initialized = False
        view = getattr(self, "detector_view", None)
        if view is not None:
            view.stop_live()
            view.beamstop_label.setText("OUT 0°")
            view.beamstop_box.setEnabled(True)
        self._beamstop_init_started = False
        self._rotation_init_started = False
        self._isg250_init_started = False
        self._stage_start_move_done = False
        self._startup_finalize_done = False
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
                pass
            self.isg250 = None
        if hasattr(self, "_set_isg250_controls_enabled"):
            self._set_isg250_controls_enabled(False)
        if getattr(self, "isg250_label", None) is not None:
            self.isg250_label.setText("X-ray: —")
        panel = getattr(self, "transmission_map_window", None)
        if panel is not None and hasattr(panel, "close_motor"):
            try:
                panel.close_motor()
            except Exception:
                pass
        try:
            from difra.gui.main_window_ext.technical.map_stage import _beamstop_close
            _beamstop_close()
        except Exception:
            pass
        if hasattr(self, "hardware_state_changed"):
            self.hardware_state_changed.emit(False)
        self._append_hw_log("Deinitialized")

    def update_xy_pos(self):
        """
        Updates the current XY position display and beam cross overlay on the scene.
        Note: Does NOT update the Stage X/Y spinboxes - those are for user input only.
        """
        if getattr(self, "hardware_initialized", False):
            try:
                if getattr(self, "hardware_client", None) is not None:
                    x, y = self.hardware_client.get_xy_position()
                elif hasattr(self, "stage_controller") and self.stage_controller is not None:
                    x, y = self.stage_controller.get_xy_position()
                else:
                    x, y = 0.0, 0.0
                    if not getattr(self, "_xy_pos_stage_unavailable_logged", False):
                        logging.debug("Stage controller unavailable while hardware_initialized=True")
                        self._xy_pos_stage_unavailable_logged = True
                if getattr(self, "_xy_pos_stage_unavailable_logged", False):
                    self._xy_pos_stage_unavailable_logged = False

                position_text = f"Current XY: ({x:.3f}, {y:.3f}) mm"
                if hasattr(self, "currentPositionLabel"):
                    self.currentPositionLabel.setText(position_text)
                if hasattr(self, "zoneCurrentPositionLabel"):
                    self.zoneCurrentPositionLabel.setText(position_text)
            except Exception as exc:
                if not getattr(self, "_xy_pos_error_logged", False):
                    logging.warning("Error reading stage position: %s", exc)
                    self._xy_pos_error_logged = True
                x, y = 0, 0
                error_text = "Current XY: (Error reading position)"
                if hasattr(self, "currentPositionLabel"):
                    self.currentPositionLabel.setText(error_text)
                if hasattr(self, "zoneCurrentPositionLabel"):
                    self.zoneCurrentPositionLabel.setText(error_text)
        else:
            x, y = 0, 0
            if getattr(self, "_xy_pos_error_logged", False):
                self._xy_pos_error_logged = False
            not_init_text = "Current XY: (Not initialized)"
            if hasattr(self, "currentPositionLabel"):
                self.currentPositionLabel.setText(not_init_text)
            if hasattr(self, "zoneCurrentPositionLabel"):
                self.zoneCurrentPositionLabel.setText(not_init_text)

        old = self.image_view.points_dict.get("beam", [])
        try:
            for itm in old:
                self.image_view.scene.removeItem(itm)
        except Exception as exc:
            logging.warning("Error removing old beam cross: %s", exc, exc_info=True)

        x_pix, y_pix = self.mm_to_pixels(x, y)

        if x_pix >= 0 and y_pix >= 0:
            size = 15
            from PyQt5.QtGui import QPen

            pen = QPen(Qt.black, 5)
            hl = self._add_beam_line(x_pix - size, y_pix, x_pix + size, y_pix, pen)
            vl = self._add_beam_line(x_pix, y_pix - size, x_pix, y_pix + size, pen)
            self.image_view.points_dict["beam"] = [hl, vl]
        else:
            self.image_view.points_dict["beam"] = []
