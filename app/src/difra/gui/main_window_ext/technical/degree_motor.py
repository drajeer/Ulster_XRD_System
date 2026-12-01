"""Marlin degree jog for the sample rotation stepper (Z on COM12).

X/Y on the same board are the He tube (see he_tube_stage.py).
"""

import logging
import threading
import time

logger = logging.getLogger(__name__)

MOTOR_BAUD = 115200
MOTOR_AXIS = "Z"  # Marlin axis letter for the rotation stepper (was X)
MOTOR_DEG = 12.0
MOTOR_MICROSTEPS = 8
# Must match Marlin M92 for the rotation axis (tuned µ8 board).
MOTOR_STEPS_PER_MM = 200.0
MOTOR_SPEED = 10.0
MOTOR_ACCEL = 30.0
# Motor degrees per degree of the sample. 1° of disk rotation commands 60° on Z.
GEAR_RATIO = 60.0
MOTOR_CURRENT = 600.0
MOTOR_INACTIVE_S = 600000  # 10000 min
# Hardware wiring: + logical turn is opposite Marlin +Z on this board.
MOTOR_INVERT_DIRECTION = True


class DegreeMotor:
    def __init__(self, port="COM12", baud=MOTOR_BAUD, current_ma=MOTOR_CURRENT,
                 speed_deg_s=MOTOR_SPEED, accel_deg_s2=MOTOR_ACCEL, axis=MOTOR_AXIS,
                 steps_per_mm=MOTOR_STEPS_PER_MM, microsteps=MOTOR_MICROSTEPS,
                 invert_direction=MOTOR_INVERT_DIRECTION):
        self.port = str(port or "COM12")
        self.baud = int(baud or MOTOR_BAUD)
        # Sent with every move (setup degree_motor: current_ma, speed_deg_s, accel_deg_s2).
        self.current_ma = float(current_ma or MOTOR_CURRENT)
        self.speed = float(speed_deg_s or MOTOR_SPEED)
        self.accel = float(accel_deg_s2 or MOTOR_ACCEL)
        self.axis = str(axis or MOTOR_AXIS).upper()[:1] or MOTOR_AXIS
        self.steps_per_mm = float(steps_per_mm or MOTOR_STEPS_PER_MM)
        self.microsteps = int(microsteps or MOTOR_MICROSTEPS)
        self.invert_direction = bool(invert_direction)
        self._ser = None
        self._lock = threading.RLock()

    def read_settings(self, wait_s=1.5):
        """Ask the board what it applies (M906 current, M92 steps/mm). Returns the reply text."""
        if not self.connected:
            raise RuntimeError("Connect the degree motor first")
        with self._lock:
            self._ser.reset_input_buffer()
            for line in ("M906", "M92"):
                self._ser.write((line + "\n").encode("ascii"))
                time.sleep(0.03)
            end = time.time() + float(wait_s)
            text = b""
            while time.time() < end:
                text += self._ser.read(self._ser.in_waiting or 1)
            return text.decode("ascii", errors="replace")

    def _drain_serial(self):
        """Drop any pending RX (CH340 often leaves stale ok after prior commands)."""
        try:
            self._ser.reset_input_buffer()
        except Exception:
            pass
        time.sleep(0.05)
        try:
            while getattr(self._ser, "in_waiting", 0):
                self._ser.read(self._ser.in_waiting)
        except Exception:
            pass

    def send_wait(self, line, timeout_s=120.0, min_s=0.0, stop=None):
        """Write one G-code line and wait for Marlin ok (used by He tube / homing).

        min_s: ignore ok replies that arrive sooner (stale buffer / false instant ok).
        If an early ok is the only reply, accept it after early_ok + 2 s of silence
        (same rule as AppData rotation_test Home both — some boards only send one ok).
        stop: if this returns True, send M410 and raise RuntimeError("stopped").
        """
        if not self.connected:
            raise RuntimeError("Connect the degree motor first")
        with self._lock:
            self._drain_serial()
            started = time.time()
            self._ser.write((str(line) + "\n").encode("ascii"))
            self._ser.flush()
            deadline = started + float(timeout_s)
            buf = ""
            early_ok_at = None
            while time.time() < deadline:
                if callable(stop) and stop():
                    self._ser.write(b"M410\n")
                    self._ser.flush()
                    raise RuntimeError("stopped")
                chunk = self._ser.read(self._ser.in_waiting or 1)
                if chunk:
                    buf += chunk.decode("ascii", errors="ignore")
                    while "\n" in buf:
                        row, buf = buf.split("\n", 1)
                        low = row.strip().lower()
                        if low == "ok" or low.startswith("ok "):
                            elapsed = time.time() - started
                            if elapsed >= float(min_s):
                                return
                            # Too early: keep waiting for a later ok (real G28 finish).
                            early_ok_at = elapsed
                else:
                    if early_ok_at is not None and (time.time() - started) >= max(
                        float(min_s), early_ok_at + 2.0
                    ):
                        return
                    time.sleep(0.01)
            if early_ok_at is not None:
                raise TimeoutError(
                    "Only an early ok (%.3f s) for %r — no later ok within %.0f s"
                    % (early_ok_at, line, float(timeout_s))
                )
            raise TimeoutError("Board did not reply ok to %r" % line)

    def summarize_settings(self, reply):
        """Short summary of an M906 / M92 reply, e.g. 'Z current 800 mA; steps/mm Z640'."""
        import re

        axis = self.axis
        parts = []
        # "Z driver current: 800" (Marlin 1.x/2.x report) or "M906 Z800" (M503-style).
        current = re.search(
            r"\b%s\d?\s+(?:driver|stepper)\s+current:\s*(\d+)" % re.escape(axis),
            reply,
            re.IGNORECASE,
        )
        if current is None:
            current = re.search(r"M906\s+%s(\d+)" % re.escape(axis), reply, re.IGNORECASE)
        if current:
            parts.append("%s current %s mA" % (axis, current.group(1)))
        steps = re.search(r"M92\s+%s([0-9.]+)" % re.escape(axis), reply, re.IGNORECASE)
        if steps:
            parts.append("steps/mm %s%s" % (axis, steps.group(1)))
        if not parts:
            lines = [line.strip() for line in reply.splitlines() if line.strip() and line.strip() != "ok"]
            return "no current/steps report (" + ("; ".join(lines[:3]) or "no reply") + ")"
        return "; ".join(parts)

    @property
    def connected(self):
        return self._ser is not None and getattr(self._ser, "is_open", False)

    def connect(self, on_status=None):
        import serial

        self.close()
        try:
            self._open_port(serial)
        except Exception as first:
            from difra.gui.main_window_ext.technical.com_port_reset import (
                reset_com_port,
                should_reset,
            )

            if not should_reset(self.port):
                raise
            logger.warning("Opening %s failed (%s). Restarting that USB device.", self.port, first)
            ok, detail = reset_com_port(self.port, on_status=on_status)
            self.close()
            if not ok:
                raise RuntimeError(
                    "Cannot open %s (%s). Restarting the USB device failed: %s"
                    % (self.port, first, detail)
                ) from first
            try:
                self._open_port(serial)
            except Exception as second:
                raise RuntimeError(
                    "Cannot open %s after restarting the USB device: %s" % (self.port, second)
                ) from second
            if callable(on_status):
                on_status("%s connected after restarting the USB device." % self.port)
        return True

    def _open_port(self, serial):
        with self._lock:
            self._ser = serial.Serial(self.port, self.baud, timeout=0.1, write_timeout=0.5)
            time.sleep(2.0)
            try:
                self._ser.reset_input_buffer()
                self._ser.reset_output_buffer()
            except Exception:
                pass
            # Do not write M115/M85/M84 here. A late ok from those was accepted as
            # G28 X finished, so X never homed. Home both sends only G28, like
            # rotation_test after the port is already idle.
            self._drain_serial()

    def quick_stop(self):
        """Marlin M410: abort the current move at once (no deceleration)."""
        if not self.connected:
            raise RuntimeError("Connect the degree motor first")
        with self._lock:
            self._ser.write(b"M410\n")
            self._ser.flush()

    def close(self):
        with self._lock:
            if self._ser is not None:
                try:
                    self._ser.close()
                except Exception:
                    pass
            self._ser = None

    def _steps_per_rev(self, microsteps):
        return 200 * int(microsteps)

    def _mm_per_degree(self, microsteps, steps_per_mm):
        """Marlin mm for one degree of the sample, including the 60:1 gearbox."""
        if not steps_per_mm:
            return None
        motor_per_rev = self._steps_per_rev(microsteps) / float(steps_per_mm)
        return GEAR_RATIO * motor_per_rev / 360.0

    def move_degrees(self, degrees, direction, axis=None, microsteps=None,
                     steps_per_mm=None, speed=None, accel=None, current=None):
        if not self.connected:
            raise RuntimeError("Connect the degree motor first")
        speed = self.speed if speed is None else speed
        accel = self.accel if accel is None else accel
        current = self.current_ma if current is None else current
        microsteps = self.microsteps if microsteps is None else microsteps
        steps_per_mm = self.steps_per_mm if steps_per_mm is None else steps_per_mm
        scale = self._mm_per_degree(microsteps, steps_per_mm)
        if scale is None:
            raise RuntimeError("Steps/mm must not be 0")
        axis = str(axis or self.axis or MOTOR_AXIS).upper()[:1]
        # Marlin "mm" is a proxy: steps = mm × M92. One sample degree is
        # GEAR_RATIO motor degrees, so
        # mm × steps_per_mm = (degrees × GEAR_RATIO / 360) × 200 × microsteps.
        # Speed and acceleration use the same scale, so °/s and °/s² stay
        # sample degrees while the motor runs 60× faster.
        # Logical +/− (UI / angle tracking) vs wired Marlin +Z may be opposite.
        sign = -1.0 if getattr(self, "invert_direction", True) else 1.0
        mm = sign * float(direction) * float(degrees) * scale
        feed = float(speed) * scale * 60.0
        accel_mm = float(accel) * scale
        ma = int(round(float(current)))
        # M204 is global. He moves restore their own accel before they run, so a
        # turn can set it to the scaled sample accel. Without this, the He value
        # (30 mm/s²) would cap the 60:1 acceleration.
        lines = [
            "M906 %s%d" % (axis, ma),
            "M201 %s%.2f" % (axis, accel_mm),
            "M203 %s%.3f" % (axis, float(speed) * scale),
            "M204 P%.2f T%.2f" % (accel_mm, accel_mm),
            "G91",
            "G1 %s%.5f F%.1f" % (axis, mm, feed),
            "G90",
        ]
        with self._lock:
            for line in lines:
                self._ser.write((line + "\n").encode("ascii"))
                time.sleep(0.03)
        return mm
