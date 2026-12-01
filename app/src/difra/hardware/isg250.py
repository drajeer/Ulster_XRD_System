"""Incoatec ISG250 generator: Port A shutter + Port B setpoints.

Port A shutter matches AppData Local Diffra/python isg250_shutter.py
(IuS_Control V1.50 Fix6): sync bit-bang OUT_MASK 0x1C / mode 0x04, then
read-modify-write bit 0x08.

Port B (kV/uA/HV) follows Source_Controls.py framing.
Close IuS_Control before connecting. Needs: ftd2xx + FTDI D2XX.
"""

from __future__ import annotations

import atexit
import json
import logging
import math
import os
import re
import sys
import threading
import time
import weakref
from pathlib import Path

logger = logging.getLogger(__name__)

# Active controller(s) for atexit / crash-best-effort shutter close.
_active_controllers: list = []


def _register_controller(ctrl):
    _active_controllers[:] = [
        ref for ref in _active_controllers if ref() is not None and ref() is not ctrl
    ]
    _active_controllers.append(weakref.ref(ctrl))


def _unregister_controller(ctrl):
    _active_controllers[:] = [
        ref for ref in _active_controllers if ref() is not None and ref() is not ctrl
    ]


def close_shutter_best_effort():
    """Close shutter on every registered controller (safe to call multiple times)."""
    for ref in list(_active_controllers):
        ctrl = ref() if ref else None
        if ctrl is None:
            continue
        try:
            with ctrl._lock:
                if ctrl._dev is not None:
                    ctrl._dev.shutter_cmd(False)
        except Exception:
            logger.debug("ISG250 emergency shutter close failed", exc_info=True)


atexit.register(close_shutter_best_effort)

IDLE = (20.0, 100.0)  # kV, uA
MAX = (50.0, 1000.0)
TUBE_NAME = "50 W HB Cu/Mo"
TUBE_CURVE = [(10, 100), (15, 300), (45, 900), (50, 1000)]
KV_MAX = 50.0
FIL_LIMIT_A = 3.2
FIL_PREHEAT_A = 2.0
RAMP_DURATION_S = 120.0
STATUS_CMDS = ("22", "14", "15", "23", "24", "25", "26", "21", "20")
FULL_KV, FULL_UA, FULL_FIL = 50.0, 2000.0, 10.0
STX, ETX = 0x02, 0x03
BIT_LOCAL, BIT_SHUTTER_CMD, BIT_SHUTTER_CLOSED, BIT_HV = 0x01, 0x08, 0x20, 0x40
# IuS_Control / isg250_shutter.py Port A bit-bang
OUT_MASK = 0x1C
BITBANG_MODE = 0x04  # synchronous bit-bang
POLL_MS = 200


def checksum(payload: str) -> int:
    s = sum(payload.encode("ascii"))
    return (((-s) & 0xFF) & 0x7F) | 0x40


def frame(cmd: str, arg: str = "") -> bytes:
    body = "%s,%s," % (cmd, arg) if arg else "%s," % cmd
    return bytes([STX]) + body.encode("ascii") + bytes([checksum(body), ETX])


def counts(value, full):
    return max(0, min(4095, round(float(value) / float(full) * 4095)))


def from_counts(value, full):
    return float(value) / 4095.0 * float(full)


def parse_cmd_number(reply, cmd):
    """Number from an ISG reply such as STX '14,1638,' checksum ETX."""
    if not reply:
        return None
    text = reply.decode("latin1", errors="ignore") if isinstance(reply, (bytes, bytearray)) else str(reply)
    match = re.search(r"%s,(\d+(?:\.\d+)?)" % re.escape(str(cmd)), text)
    if not match:
        return None
    try:
        return float(match.group(1))
    except ValueError:
        return None


_SETPOINT_PATH = Path(r"C:\Users\mraje\AppData\Local\Diffra\isg250_setpoint.json")


def remember_setpoint(kv, ua):
    try:
        _SETPOINT_PATH.parent.mkdir(parents=True, exist_ok=True)
        _SETPOINT_PATH.write_text(
            json.dumps({"kv": float(kv), "ua": float(ua)}) + "\n",
            encoding="utf-8",
        )
    except Exception:
        logger.debug("Could not remember ISG setpoint", exc_info=True)


def remembered_setpoint():
    try:
        data = json.loads(_SETPOINT_PATH.read_text(encoding="utf-8"))
        return float(data["kv"]), float(data["ua"])
    except Exception:
        return None


def allowed_ua(kv: float) -> float:
    pts = TUBE_CURVE
    if kv < pts[0][0]:
        return 0.0
    if kv >= pts[-1][0]:
        return float(pts[-1][1])
    for (k0, u0), (k1, u1) in zip(pts, pts[1:]):
        if k0 <= kv <= k1:
            return u0 + (u1 - u0) * (kv - k0) / (k1 - k0)
    return 0.0


def clamp_target(kv, ua):
    kv = max(0.0, min(float(kv), KV_MAX))
    return kv, min(float(ua), allowed_ua(kv))


def settings_from_config(config=None):
    block = {}
    if isinstance(config, dict):
        raw = config.get("isg250")
        if isinstance(raw, dict):
            block = raw

    def _num(key, default):
        try:
            value = float(block.get(key, default))
        except (TypeError, ValueError):
            return default
        return value if value > 0 else default

    enabled = block.get("enabled", True)
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() not in {"0", "false", "off", "no"}
    idle_kv = _num("idle_kv", IDLE[0])
    idle_ua = _num("idle_ua", IDLE[1])
    max_kv = _num("max_kv", MAX[0])
    max_ua = _num("max_ua", MAX[1])
    return {
        "enabled": bool(enabled),
        "idle": clamp_target(idle_kv, idle_ua),
        "max": clamp_target(max_kv, max_ua),
        "ramp_duration_s": _num("ramp_duration_s", RAMP_DURATION_S),
        "tube_name": str(block.get("tube_name") or TUBE_NAME),
        "simulate": bool(block.get("simulate", False)),
    }


def _import_ftd2xx():
    """Import ftd2xx from site-packages or install-local runtime-packages."""
    try:
        import ftd2xx

        return ftd2xx
    except ImportError:
        pass

    roots = []
    env_root = os.environ.get("DIFFRA_INSTALL_ROOT")
    if env_root:
        roots.append(Path(env_root) / "runtime-packages")
    here = Path(__file__).resolve()
    # app/src/difra/hardware/isg250.py -> install root at parents[4]
    for idx in (4, 3, 5):
        if len(here.parents) > idx:
            roots.append(here.parents[idx] / "runtime-packages")
    roots.append(Path(r"C:\ProgramData\Diffra\Ulster_Copper_2\runtime-packages"))

    seen = set()
    for root in roots:
        key = str(root.resolve()) if root.exists() else str(root)
        if key in seen:
            continue
        seen.add(key)
        if root.is_dir():
            path = str(root)
            if path not in sys.path:
                sys.path.insert(0, path)
            try:
                import ftd2xx

                return ftd2xx
            except ImportError:
                continue

    raise ImportError(
        "No module named 'ftd2xx'. From Diffra GUI python run: "
        'python -m pip install -t "%DIFFRA_INSTALL_ROOT%\\runtime-packages" ftd2xx'
    )


class ISGDevice:
    def __init__(self):
        ftd2xx = _import_ftd2xx()

        by_desc = 2
        self.b = ftd2xx.openEx(b"ISG-250 B", by_desc)
        self.b.setBaudRate(9600)
        self.b.setDataCharacteristics(8, 0, 0)
        self.b.setFlowControl(0)
        self.b.setTimeouts(500, 500)
        self.b.purge()
        self.a = ftd2xx.openEx(b"ISG-250 A", by_desc)
        self._setup_shutter_pins()

    def _setup_shutter_pins(self):
        """Same Port A init as isg250_shutter.py / IuS_Control."""
        self.a.setBitMode(0x00, 0x00)
        self.a.setBitMode(OUT_MASK, BITBANG_MODE)
        self.a.purge()

    def _read_b(self):
        n = self.b.getQueueStatus()
        return self.b.read(n) if n else b""

    def send(self, cmd, arg=""):
        self.b.write(frame(cmd, arg))
        time.sleep(0.15)
        return self._read_b()

    def keepalive(self):
        self.b.write(frame("20"))
        return self._read_b()

    def port_a(self):
        """Read Port A pins only (do not rewrite — that fought the shutter)."""
        return int(self.a.getBitMode())

    def shutter_cmd(self, on):
        """Read-modify-write bit 0x08 (same as isg250_shutter.py)."""
        state = int(self.a.getBitMode())
        out = (state | BIT_SHUTTER_CMD) if on else (state & ~BIT_SHUTTER_CMD & 0xFF)
        self.a.write(bytes([out]))
        time.sleep(0.05)
        try:
            self.a.purge(1)
        except Exception:
            self.a.purge()
        return out

    def close(self):
        try:
            self.shutter_cmd(False)
            self.a.setBitMode(0x00, 0x00)
        finally:
            try:
                self.a.close()
            finally:
                self.b.close()


class FakeISGDevice:
    def __init__(self):
        self.hv = True
        self.shutter = False
        self._bits = BIT_HV | BIT_SHUTTER_CLOSED

    def send(self, cmd, arg=""):
        if cmd == "99":
            self.hv = arg == "1"
            if self.hv:
                self._bits |= BIT_HV
            else:
                self._bits &= ~BIT_HV & 0xFF
        return b"(simulated)"

    def keepalive(self):
        return b"(simulated)"

    def port_a(self):
        return int(self._bits)

    def shutter_cmd(self, on):
        if on:
            self._bits = (self._bits | BIT_SHUTTER_CMD) & ~BIT_SHUTTER_CLOSED
            self.shutter = True
        else:
            self._bits = (self._bits & ~BIT_SHUTTER_CMD) | BIT_SHUTTER_CLOSED
            self.shutter = False
        return int(self._bits)

    def close(self):
        self.shutter_cmd(False)


class ISG250Controller:
    """Thread-safe ISG250 control for Diffra."""

    def __init__(self, config=None, on_status=None):
        self._cfg = settings_from_config(config)
        self._on_status = on_status
        self._lock = threading.RLock()
        self._dev = None
        self.cur = (0.0, 0.0)
        self._ramp_stop = threading.Event()
        self._ramp_thread = None
        self._ramping = False
        self._fail_count = 0
        self._hv_started = False

    @property
    def connected(self):
        return self._dev is not None

    @property
    def ramping(self):
        return self._ramping

    @property
    def settings(self):
        return dict(self._cfg)

    def _status(self, text):
        logger.info("ISG250: %s", text)
        if callable(self._on_status):
            try:
                self._on_status(text)
            except Exception:
                pass

    def connect(self):
        if self._dev is not None:
            return True
        if not self._cfg["enabled"]:
            self._status("ISG250 disabled in setup")
            return False
        with self._lock:
            try:
                self._dev = FakeISGDevice() if self._cfg["simulate"] else ISGDevice()
            except Exception as exc:
                self._dev = None
                raise RuntimeError(
                    "ISG250 connect failed: %s\nClose IuS_Control if it is open." % exc
                ) from exc
            self._status(
                "ISG250 connected (%s)%s"
                % (self._cfg["tube_name"], " [simulate]" if self._cfg["simulate"] else "")
            )
            # Never open on startup — always force closed.
            try:
                self._dev.shutter_cmd(False)
                self._status("Shutter closed on connect")
            except Exception as exc:
                self._status("Shutter close on connect failed: %s" % exc)
            for cmd in STATUS_CMDS:
                self._tx(cmd)
        _register_controller(self)
        return True

    def close(self):
        self.cancel_ramp()
        with self._lock:
            if self._dev is None:
                _unregister_controller(self)
                return
            try:
                self._dev.shutter_cmd(False)
                self._status("Shutter closed")
            except Exception:
                pass
            try:
                self._dev.close()
            except Exception as exc:
                self._status("ISG250 close warning: %s" % exc)
            self._dev = None
            self._hv_started = False
            self._status("ISG250 disconnected")
        _unregister_controller(self)

    def _tx(self, cmd, arg=""):
        if self._dev is None:
            raise RuntimeError("ISG250 not connected")
        try:
            reply = self._dev.send(cmd, arg)
            self._fail_count = 0
            return reply
        except Exception as exc:
            self._fail_count += 1
            self._status("ISG250 COMMS ERROR (%d): %s" % (self._fail_count, exc))
            if self._fail_count >= 3:
                self.cancel_ramp()
                try:
                    self._dev.shutter_cmd(False)
                except Exception:
                    pass
            raise

    def keepalive(self):
        with self._lock:
            if self._dev is None:
                return
            try:
                self._dev.keepalive()
            except Exception as exc:
                self._status("ISG250 keepalive: %s" % exc)

    def poll_status(self):
        """Return dict: remote, hv, shutter_closed, raw (or None if unavailable)."""
        with self._lock:
            if self._dev is None:
                return None
            try:
                v = int(self._dev.port_a())
            except Exception as exc:
                self._status("ISG250 Port A read: %s" % exc)
                return None
        return {
            "raw": v,
            "remote": not bool(v & BIT_LOCAL),
            "hv": bool(v & BIT_HV),
            "shutter_closed": bool(v & BIT_SHUTTER_CLOSED),
            "shutter_cmd": bool(v & BIT_SHUTTER_CMD),
            "kv": self.cur[0],
            "ua": self.cur[1],
            "ramping": self._ramping,
        }

    def set_shutter(self, want_open, force=False):
        """Command shutter. Generator usually needs remote mode + HV (unless force)."""
        with self._lock:
            if self._dev is None:
                raise RuntimeError("ISG250 not connected")
            try:
                v = int(self._dev.port_a())
            except Exception:
                v = 0
            remote = not bool(v & BIT_LOCAL)
            hv = bool(v & BIT_HV)
            if want_open and not force and not (remote and hv):
                raise RuntimeError(
                    "Generator not ready for shutter open:\n"
                    "  remote mode: %s\n"
                    "  HV active:   %s\n"
                    "Use Power up first, set remote on the generator, or hold Shift."
                    % ("yes" if remote else "NO", "yes" if hv else "NO")
                )
            out = self._dev.shutter_cmd(bool(want_open))
            self._status(
                "Shutter %s (wrote 0x%02X)"
                % ("OPEN" if want_open else "CLOSE", int(out) & 0xFF)
            )
        # Brief settle then report readback (same idea as isg250_shutter.py).
        time.sleep(0.15)
        status = self.poll_status()
        if status is not None:
            is_open = not status.get("shutter_closed", True)
            ok = is_open == bool(want_open)
            self._status(
                "Shutter readback: %s, HV %s, %s%s"
                % (
                    "OPEN" if is_open else "closed",
                    "active" if status.get("hv") else "inactive",
                    "remote" if status.get("remote") else "LOCAL",
                    "" if ok else "  <- generator did not follow",
                )
            )

    def start_hv(self):
        with self._lock:
            if self._hv_started:
                return
            self._tx("99", "1")
            self._tx("22")
            self._tx("13", "%04d" % counts(FIL_LIMIT_A, FULL_FIL))
            self._tx("12", "%04d" % counts(FIL_PREHEAT_A, FULL_FIL))
            self._hv_started = True
            self._status("ISG250 HV enabled + filament limits")

    def send_setpoint(self, kv, ua):
        kv, ua = clamp_target(kv, ua)
        with self._lock:
            self.cur = (kv, ua)
            self._tx("10", "%04d" % counts(kv, FULL_KV))
            self._tx("11", "%04d" % counts(ua, FULL_UA))
        remember_setpoint(kv, ua)
        self._status("Setpoint %.1f kV / %.0f uA" % (kv, ua))

    def _level_on_curve(self, kv, ua, slack=50.0):
        """False when uA is impossible for this kV (e.g. ~999 uA at Idle kV)."""
        try:
            kv = float(kv)
            ua = float(ua)
        except (TypeError, ValueError):
            return False
        if kv < 0 or kv > KV_MAX + 1 or ua < 0 or ua > FULL_UA + 1:
            return False
        return ua <= allowed_ua(kv) + float(slack)

    def _sanitize_cur(self):
        """Drop software cur when it is above the tube curve (stale ~999 uA)."""
        kv, ua = self.cur
        if (kv >= 0.5 or ua >= 1.0) and not self._level_on_curve(kv, ua):
            self._status(
                "Clearing invalid setpoint %.1f kV / %.0f uA (above tube curve)"
                % (kv, ua)
            )
            self.cur = (0.0, 0.0)

    def read_output(self):
        """Present kV (command 14) and uA (command 15). None if the reply cannot be read."""
        with self._lock:
            try:
                kv_reply = self._tx("14")
                ua_reply = self._tx("15")
            except Exception as exc:
                self._status("Could not read kV/uA: %s" % exc)
                return None
            kv_counts = parse_cmd_number(kv_reply, "14")
            ua_counts = parse_cmd_number(ua_reply, "15")
            if kv_counts is None and ua_counts is None:
                self._status("kV/uA readback not understood: 14=%r 15=%r" % (kv_reply, ua_reply))
                return None
            kv = from_counts(kv_counts, FULL_KV) if kv_counts is not None else self.cur[0]
            ua = from_counts(ua_counts, FULL_UA) if ua_counts is not None else self.cur[1]
            if kv < 0 or kv > KV_MAX + 1 or ua < 0 or ua > FULL_UA + 1:
                self._status(
                    "kV/uA readback out of range: %.1f kV / %.0f uA (14=%r 15=%r)"
                    % (kv, ua, kv_reply, ua_reply)
                )
                return None
            # Pegged ~999 uA at low kV is not a real tube point (curve max at 20 kV is ~400 uA).
            # Treating it as live would skip Idle on Power up and leave the ramp stuck at 999.
            limit = allowed_ua(kv)
            if ua > limit + 50.0:
                self._status(
                    "kV/uA readback above tube curve: %.1f kV / %.0f uA (allowed ~%.0f uA); ignored"
                    % (kv, ua, limit)
                )
                return None
            if kv < 0.5 and ua < 1.0:
                self._status("kV/uA readback looks like zero: 14=%r 15=%r" % (kv_reply, ua_reply))
            # Near Max, DAC rounding often reports 999 for a 1000 uA setpoint — snap it.
            max_kv, max_ua = self._cfg["max"]
            if abs(kv - float(max_kv)) <= 2.0 and abs(ua - float(max_ua)) <= 2.0:
                kv, ua = float(max_kv), float(max_ua)
            reading = (round(kv, 1), float(round(ua)))
            # Keep software setpoint in sync when Diffra connected after an external Power up.
            # Never fight an active ramp with a lagging / noisy readback.
            if not self._ramping and (reading[0] >= 0.5 or reading[1] >= 1.0):
                self.cur = reading
            return reading

    def present_level(self, attempts=3):
        """Best estimate of present kV/uA: live readback, else cur, else remembered if HV on.

        Returns (kv, ua, source) where source is 'readback', 'setpoint', 'remembered', or 'unknown'.
        Remembered/setpoint are never used when they sit above the tube curve.
        """
        self._sanitize_cur()
        for _ in range(max(1, int(attempts))):
            try:
                reading = self.read_output()
            except Exception:
                reading = None
            if reading is not None:
                return float(reading[0]), float(reading[1]), "readback"
            time.sleep(0.25)
        if (self.cur[0] >= 0.5 or self.cur[1] >= 1.0) and self._level_on_curve(*self.cur):
            return float(self.cur[0]), float(self.cur[1]), "setpoint"
        saved = remembered_setpoint()
        hv = False
        try:
            status = self.poll_status()
            hv = bool(status and status.get("hv"))
        except Exception:
            hv = False
        if saved is not None and hv and self._level_on_curve(saved[0], saved[1]):
            # Do not promote remembered Max into self.cur — that made Power up
            # skip Idle when live readback was junk (~999 uA) and left the tube stuck.
            return float(saved[0]), float(saved[1]), "remembered"
        return 0.0, 0.0, "unknown"

    def is_near_max(self, kv_tol=2.0, ua_tol=80.0, require_readback=False):
        """True when present level is at/near configured Max (50 kV / 1000 uA)."""
        max_kv, max_ua = self._cfg["max"]
        kv, ua, source = self.present_level()
        if require_readback and source != "readback":
            return False
        return abs(kv - float(max_kv)) <= float(kv_tol) and abs(ua - float(max_ua)) <= float(ua_tol)

    def cancel_ramp(self):
        self._ramp_stop.set()
        thread = self._ramp_thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        self._ramp_thread = None
        self._ramping = False

    def go_idle(self):
        """Power down: ramp to idle over ramp_duration_s."""
        self._start_ramp(self._cfg["idle"], label="Power down")

    def go_max(self):
        """Power up: ramp to max over ramp_duration_s."""
        self._start_ramp(self._cfg["max"], label="Power up")

    def emergency_idle(self):
        """Close shutter and jump to idle (no ramp)."""
        self.cancel_ramp()
        with self._lock:
            if self._dev is None:
                return
            try:
                self._dev.shutter_cmd(False)
            except Exception:
                pass
            if self.cur != (0.0, 0.0):
                self.send_setpoint(*self._cfg["idle"])
        self._status("EMERGENCY: shutter closed, Idle setpoint")

    def _start_ramp(self, target, label="Ramp"):
        if self._dev is None:
            raise RuntimeError("ISG250 not connected")
        if self._ramping:
            raise RuntimeError("ISG250 ramp already running")
        target = clamp_target(*target)
        self.cancel_ramp()
        self._ramp_stop.clear()
        self._ramping = True

        def worker():
            try:
                kv, ua, source = self.present_level(attempts=3)
                # Only adopt live / on-curve setpoints. Never adopt remembered Max into
                # cur — that skipped Idle when readback was a bogus ~999 uA.
                if source == "readback":
                    self.cur = (kv, ua)
                    self._status("Generator is %.1f kV / %.0f uA (%s)" % (kv, ua, source))
                elif source == "setpoint":
                    self._status("Generator setpoint %.1f kV / %.0f uA (no live readback)" % (kv, ua))
                else:
                    self._status("Generator level unknown (%s) — will establish Idle if Power up" % source)
                if label == "Power down" and self.cur[0] + 0.2 < target[0]:
                    self._status(
                        "Power down stopped: present level is %.1f kV / %.0f uA, "
                        "below %.1f kV / %.0f uA. Not ramping up from zero."
                        % (self.cur[0], self.cur[1], target[0], target[1])
                    )
                    return
                idle = tuple(self._cfg["idle"])
                # Power up must start at Idle (20 kV / 100 uA), never from 0 and never
                # from a stale ~999 uA / remembered Max that skipped Idle.
                if label == "Power up":
                    live_near_max = source == "readback" and (
                        abs(kv - target[0]) <= 2.0 and abs(ua - target[1]) <= 80.0
                    )
                    near_idle = (
                        abs(self.cur[0] - idle[0]) <= 1.0
                        and abs(self.cur[1] - idle[1]) <= 25.0
                        and self._level_on_curve(*self.cur)
                    )
                    if live_near_max:
                        self.send_setpoint(*target)
                        self._status("%s: already at Max (live readback) — no ramp" % label)
                        return
                    if source != "readback":
                        self._status(
                            "Power up: no trustworthy live readback (%s) — forcing Idle then ramp"
                            % source
                        )
                    self.start_hv()
                    if not near_idle:
                        self._status(
                            "Power up: establish Idle %.0f kV / %.0f uA first"
                            % (idle[0], idle[1])
                        )
                        self.send_setpoint(*idle)
                        # Give the supply time to leave a pegged ~999 uA state.
                        if self._ramp_stop.wait(3.0):
                            self._status("%s cancelled" % label)
                            return
                        # Re-assert Idle once more if readback still looks insane.
                        try:
                            check = self.read_output()
                        except Exception:
                            check = None
                        if check is None or not self._level_on_curve(check[0], check[1], slack=80.0):
                            self.send_setpoint(*idle)
                            if self._ramp_stop.wait(2.0):
                                self._status("%s cancelled" % label)
                                return
                    # Ramp from Idle setpoint even if a later readback pegs high.
                    self.cur = idle
                elif target != (0.0, 0.0) and self.cur == (0.0, 0.0):
                    self.start_hv()
                duration = float(self._cfg["ramp_duration_s"])
                start = self.cur
                dkv = abs(target[0] - start[0])
                dua = abs(target[1] - start[1])
                if dkv < 1e-6 and dua < 1e-6:
                    self.send_setpoint(*target)
                    self._status("%s: already at setpoint" % label)
                    return
                # Aim for ~30 steps so Idle↔Max (~30 kV) lands near 120 s.
                n = max(1, int(math.ceil(max(dkv / 1.0, dua / 30.0, 1.0))))
                interval = max(0.2, duration / float(n))
                step_kv = dkv / float(n) if dkv else 0.0
                step_ua = dua / float(n) if dua else 0.0
                self._status(
                    "%s: %.1f kV / %.0f uA → %.1f kV / %.0f uA in ~%.0f s (%d steps)"
                    % (label, start[0], start[1], target[0], target[1], duration, n)
                )
                for _ in range(n):
                    if self._ramp_stop.is_set():
                        self._status("%s cancelled" % label)
                        return
                    ckv, cua = self.cur
                    tkv, tua = target
                    if tkv >= ckv:
                        nkv = min(ckv + step_kv, tkv)
                    else:
                        nkv = max(ckv - step_kv, tkv)
                    if tua >= cua:
                        nua = min(cua + step_ua, tua)
                    else:
                        nua = max(cua - step_ua, tua)
                    # When lowering kV, pull current down onto the tube curve first.
                    nua = min(nua, allowed_ua(nkv))
                    if abs(nkv - ckv) < 1e-9 and abs(nua - cua) < 1e-9:
                        break
                    self.send_setpoint(nkv, nua)
                    if self._ramp_stop.wait(interval):
                        self._status("%s cancelled" % label)
                        return
                if not self._ramp_stop.is_set():
                    self.send_setpoint(*target)
                    self.cur = (float(target[0]), float(target[1]))
                    self._status("%s complete: %.1f kV / %.0f uA" % (label, target[0], target[1]))
            except Exception as exc:
                self._status("%s failed: %s" % (label, exc))
                logger.exception("ISG250 ramp failed")
            finally:
                self._ramping = False

        self._ramp_thread = threading.Thread(target=worker, name="isg250-ramp", daemon=True)
        self._ramp_thread.start()
