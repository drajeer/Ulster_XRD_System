"""He-tube XY on the same Marlin board as rotation (COM12).

Startup home is rotation_test Home both and then stop:
  drain, G28 X R0 (wait for ok), G28 Y R0 (wait for ok). No G1, no M-codes.
  He out (2 cm): home X (G28 X R0), then X→0, then Y→he_out_y, then X→he_out_x
  He in  (17 cm): Y→he_in_y, then X→he_in_x. X does not go to 0.
"""

from __future__ import annotations

import logging
import threading
import time

from difra.gui.main_window_ext.technical.degree_motor import GEAR_RATIO

logger = logging.getLogger(__name__)

AXES = ("X", "Y", "Z")
# Tuned µ8 board (verified in rotation_test): X800 Y320 Z200.
DEFAULT_STEPS_MM = {"X": 800.0, "Y": 320.0, "Z": 200.0}
DEFAULT_RUN_MA = {"X": 600, "Y": 800, "Z": 600}
DEFAULT_STALL = {"X": 90, "Y": 100, "Z": 100}
DEFAULT_SPEED = {"X": 10.0, "Y": 10.0, "Z": 10.0}  # mm/s (Z unused for He)
DEFAULT_ACCEL = 30.0  # mm/s²
HE_IN_Y = 155.0
HE_IN_X = 100.0
HE_OUT_X = 5.0
HE_OUT_Y = 5.0
HOME_TIMEOUT_S = 120.0
MOVE_TIMEOUT_S = 120.0

# One He move / home at a time (shared with rotation via motor lock too).
_he_lock = threading.Lock()


def he_tube_settings(config=None):
    """Defaults from he_tube.py, overridable via setup he_tube {…}."""
    block = {}
    if isinstance(config, dict):
        raw = config.get("he_tube")
        if isinstance(raw, dict):
            block = raw

    def _map(key, default):
        value = block.get(key, default)
        if not isinstance(value, dict):
            return dict(default)
        out = dict(default)
        for axis in AXES:
            if axis in value:
                try:
                    out[axis] = type(default[axis])(value[axis])
                except (TypeError, ValueError):
                    pass
        return out

    def _num(key, default, *, allow_zero=False):
        try:
            value = float(block.get(key, default))
        except (TypeError, ValueError):
            return default
        if allow_zero:
            return value if value >= 0 else default
        return value if value > 0 else default

    enabled = block.get("enabled", True)
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() not in {"0", "false", "off", "no"}
    return {
        "enabled": bool(enabled),
        "steps_per_mm": _map("steps_per_mm", DEFAULT_STEPS_MM),
        "run_ma": _map("run_ma", DEFAULT_RUN_MA),
        "stall": _map("stall", DEFAULT_STALL),
        "speed_mm_s": _map("speed_mm_s", DEFAULT_SPEED),
        "accel_mm_s2": _num("accel_mm_s2", DEFAULT_ACCEL),
        "he_in_x_mm": _num("he_in_x_mm", HE_IN_X),
        "he_in_y_mm": _num("he_in_y_mm", HE_IN_Y),
        "he_out_x_mm": _num("he_out_x_mm", HE_OUT_X, allow_zero=True),
        "he_out_y_mm": _num("he_out_y_mm", HE_OUT_Y, allow_zero=True),
    }


def rotation_test_connect_lines():
    """Lines rotation_test sends on Connect, with its default UI values.

    Axis combo starts on Z, accel is 30 °/s², steps are ready, so M92 is included.
    Z speed and accel are sample degrees converted with the 60:1 gearbox,
    the same way as rotation_test.
    """
    full_steps = 200
    micro = 8
    steps = {"X": 800.0, "Y": 320.0, "Z": 200.0}
    run_ma = {"X": 600, "Y": 800, "Z": 600}
    stall = {"X": 90, "Y": 100, "Z": 100}
    speed_user = {"X": 10.0, "Y": 10.0, "Z": 10.0}  # X/Y mm/s, Z sample °/s
    mm_per_deg = GEAR_RATIO * (full_steps * micro / steps["Z"]) / 360.0
    accel_mm = 30.0 * mm_per_deg
    speed_mm = {
        "X": speed_user["X"],
        "Y": speed_user["Y"],
        "Z": speed_user["Z"] * mm_per_deg,
    }
    return [
        "M92 " + " ".join("%s%.3f" % (axis, steps[axis]) for axis in AXES),
        "M201 " + " ".join("%s%.4f" % (axis, accel_mm) for axis in AXES),
        "M203 " + " ".join("%s%.5f" % (axis, speed_mm[axis]) for axis in AXES),
        "M204 P%.4f T%.4f" % (accel_mm, accel_mm),
        "M85 S600000",
        "M84 S600000",
        "M906 " + " ".join("%s%d" % (axis, run_ma[axis]) for axis in AXES),
        "M914 " + " ".join("%s%d" % (axis, stall[axis]) for axis in AXES),
    ]


def apply_board_settings(motor, config=None, on_status=None):
    """Write M92 / M203 / M906 / M914 for X Y Z (same as he_tube startup)."""
    settings = he_tube_settings(config)
    if not settings["enabled"]:
        return settings
    steps = settings["steps_per_mm"]
    speed = settings["speed_mm_s"]
    accel = settings["accel_mm_s2"]
    current = settings["run_ma"]
    stall = settings["stall"]
    lines = [
        "M92 " + " ".join("%s%.3f" % (a, steps[a]) for a in AXES),
        "M201 " + " ".join("%s%.4f" % (a, accel) for a in AXES),
        "M203 " + " ".join("%s%.5f" % (a, speed[a]) for a in AXES),
        "M204 P%.4f T%.4f" % (accel, accel),
        "M85 S600000",
        "M84 S600000",
        "M906 " + " ".join("%s%d" % (a, int(current[a])) for a in AXES),
        "M914 " + " ".join("%s%d" % (a, int(stall[a])) for a in AXES),
    ]
    if on_status:
        on_status("He tube: applying board settings…")
    for line in lines:
        motor.send_wait(line, timeout_s=10.0)
    return settings


def home_xy(motor, on_status=None):
    """Copy of rotation_test Home both (_home_both_worker + _send_wait_ok).

    sleep 0.05, drain, G28 X R0, block until ok, G28 Y R0, block until ok.
    No other G-code in this function.
    """
    if on_status:
        on_status("Home both: G28 X R0 → wait ok (≥0.15 s) → G28 Y R0 → wait ok")
    time.sleep(0.05)
    motor._drain_serial()
    timings = []
    for axis in ("X", "Y"):
        line = "G28 %s R0" % axis
        if on_status:
            on_status("> %s — waiting for ok" % line)
        t0 = time.time()
        # min_s=0.15, or the only early ok plus 2 s of silence. Same as rotation_test.
        motor.send_wait(line, timeout_s=HOME_TIMEOUT_S, min_s=0.15)
        elapsed = time.time() - t0
        timings.append((axis, elapsed))
        if on_status:
            on_status("Home both: accepted ok for %r after %.2f s" % (line, elapsed))
    if on_status:
        on_status(
            "Home both OK — "
            + ", ".join("%s %.2f s" % (axis, elapsed) for axis, elapsed in timings)
            + " (X=Y=0)"
        )
    return {"X": 0.0, "Y": 0.0}


def _restore_xy_motion(motor, settings):
    """Keep He X/Y max speed/accel after any Z rotation commands."""
    speed = settings["speed_mm_s"]
    accel = settings["accel_mm_s2"]
    motor.send_wait(
        "M203 X%.5f Y%.5f" % (speed["X"], speed["Y"]),
        timeout_s=5.0,
    )
    motor.send_wait(
        "M201 X%.4f Y%.4f" % (accel, accel),
        timeout_s=5.0,
    )
    motor.send_wait("M204 P%.4f T%.4f" % (accel, accel), timeout_s=5.0)


def _move_axis_and_wait(motor, axis, target, speed_mm_s, pos, label, on_status=None, stop=None):
    """One absolute axis move; always wait M400 so the next axis does not start early."""
    if callable(stop) and stop():
        raise RuntimeError("stopped")
    feed = float(speed_mm_s[axis]) * 60.0
    if on_status:
        on_status("%s — %s → %.3f mm" % (label, axis, target))
    motor.send_wait(
        "G1 %s%.3f F%.1f" % (axis, float(target), feed),
        timeout_s=MOVE_TIMEOUT_S,
        stop=stop,
    )
    motor.send_wait("M400", timeout_s=MOVE_TIMEOUT_S, stop=stop)
    pos[axis] = float(target)
    return pos


def _home_x(motor, pos, on_status=None, stop=None):
    """G28 X R0 and wait until the ok, same rule as Home both. X is then 0."""
    if callable(stop) and stop():
        raise RuntimeError("stopped")
    line = "G28 X R0"
    if on_status:
        on_status("He out — home X first: %s" % line)
    motor.send_wait(line, timeout_s=HOME_TIMEOUT_S, min_s=0.15, stop=stop)
    pos["X"] = 0.0
    if on_status:
        on_status("He out — X homed")
    return pos


def _force_x_to_zero(motor, speed_mm_s, pos, label, on_status=None, stop=None):
    """ALWAYS command X→0 and wait until settled. Never skip on software position.

    Skipping X→0 when software thought X was already 0 is what allowed Y to move
    while X was still extended (detector collision risk).
    """
    motor.send_wait("G90", timeout_s=5.0, stop=stop)
    if on_status:
        on_status("%s — FORCE X → 0.000 (must complete before any Y move)" % label)
    return _move_axis_and_wait(
        motor, "X", 0.0, speed_mm_s, pos, label, on_status=on_status, stop=stop
    )


def _run_sequence(motor, sequence, speed_mm_s, pos, label, on_status=None, stop=None):
    """Legacy helper. Prefer he_out/he_in which force X→0 before Y."""
    motor.send_wait("G90", timeout_s=5.0, stop=stop)
    for axis, target in sequence:
        if callable(stop) and stop():
            raise RuntimeError("stopped")
        # Never skip an X→0 step based on software pos.
        force = axis == "X" and abs(float(target)) < 0.001
        if (
            not force
            and pos.get(axis) is not None
            and abs(float(pos[axis]) - float(target)) < 0.001
        ):
            continue
        _move_axis_and_wait(
            motor, axis, target, speed_mm_s, pos, label, on_status=on_status, stop=stop
        )
    return pos


def he_out(motor, config=None, pos=None, on_status=None, stop=None):
    """2 cm: home X, then FORCE X→0 + M400, then Y→he_out_y, then X→he_out_x."""
    settings = he_tube_settings(config)
    pos = dict(pos or {})
    speed = settings["speed_mm_s"]
    out_x = float(settings["he_out_x_mm"])
    out_y = float(settings["he_out_y_mm"])
    _restore_xy_motion(motor, settings)
    if on_status:
        on_status("He out: home X, then X→0, Y→%.3f, X→%.3f" % (out_y, out_x))
    pos = _home_x(motor, pos, on_status=on_status, stop=stop)
    pos = _force_x_to_zero(motor, speed, pos, "He out", on_status=on_status, stop=stop)
    pos = _move_axis_and_wait(
        motor, "Y", out_y, speed, pos, "He out", on_status=on_status, stop=stop
    )
    if abs(out_x) >= 0.001:
        pos = _move_axis_and_wait(
            motor, "X", out_x, speed, pos, "He out", on_status=on_status, stop=stop
        )
    return pos


def he_in(motor, config=None, pos=None, on_status=None, stop=None):
    """17 cm: Y→he_in_y, then X→he_in_x. No trip through X=0."""
    settings = he_tube_settings(config)
    pos = dict(pos or {})
    speed = settings["speed_mm_s"]
    in_x = float(settings["he_in_x_mm"])
    in_y = float(settings["he_in_y_mm"])
    _restore_xy_motion(motor, settings)
    if on_status:
        on_status("He in: Y→%.3f, then X→%.3f" % (in_y, in_x))
    pos = _move_axis_and_wait(
        motor, "Y", in_y, speed, pos, "He in", on_status=on_status, stop=stop
    )
    pos = _move_axis_and_wait(
        motor, "X", in_x, speed, pos, "He in", on_status=on_status, stop=stop
    )
    return pos


def apply_for_distance_cm(motor, distance_cm, config=None, pos=None, on_status=None, stop=None):
    """2 cm → He out; 17 cm → He in."""
    from difra.gui.main_window_ext.technical.distance_settings import nearest_distance

    cm = nearest_distance(distance_cm)
    if abs(cm - 17.0) < 0.5:
        if on_status:
            on_status("He tube: 17 cm → He in")
        return he_in(motor, config=config, pos=pos, on_status=on_status, stop=stop)
    if on_status:
        on_status("He tube: 2 cm → He out")
    return he_out(motor, config=config, pos=pos, on_status=on_status, stop=stop)


def startup_home_and_apply(motor, distance_cm, config=None, on_status=None):
    """Connect settings, Home both, then 2 cm (He out: X→0, Y→5, X→5).

    distance_cm is ignored. The post-home move is always 2 cm.
    """
    del distance_cm
    settings = he_tube_settings(config)
    if not settings["enabled"]:
        if on_status:
            on_status("He tube disabled in setup")
        return None
    if not getattr(motor, "connected", False):
        raise RuntimeError("COM12 is not connected")
    if not _he_lock.acquire(blocking=False):
        raise RuntimeError("He tube is already busy")
    try:
        if on_status:
            on_status("COM12 connected. Sending rotation_test Connect commands…")
        for line in rotation_test_connect_lines():
            if on_status:
                on_status("Connect > %s" % line)
            motor.send_wait(line, timeout_s=10.0)
            if on_status:
                on_status("Connect ok < %s" % line)
        pos = home_xy(motor, on_status=on_status)
        if on_status:
            on_status("Home both complete. Moving to 2 cm (X→0, then Y, then X)")
        return he_out(motor, config=config, pos=pos, on_status=on_status)
    finally:
        _he_lock.release()


def recover_and_move(motor, distance_cm, config=None, on_status=None, stop=None):
    """After a failed He move: restart the COM12 USB device, reconnect, Home both,
    go to 2 cm (same as startup), then on to distance_cm if that is 17 cm.
    """
    from difra.gui.main_window_ext.technical.com_port_reset import reset_com_port
    from difra.gui.main_window_ext.technical.distance_settings import nearest_distance

    port = getattr(motor, "port", "COM12")
    if on_status:
        on_status("He tube recovery: restarting %s (disable/enable)" % port)
    motor.close()
    ok, detail = reset_com_port(port, on_status=on_status)
    if not ok:
        # Still try to open; connect() restarts the device again if the open fails.
        if on_status:
            on_status("He tube recovery: restart reported %s; reconnecting anyway" % detail)
    motor.connect(on_status=on_status)
    if callable(stop) and stop():
        raise RuntimeError("stopped")
    pos = startup_home_and_apply(motor, None, config=config, on_status=on_status)
    if abs(nearest_distance(distance_cm) - 17.0) < 0.5:
        pos = move_for_distance(
            motor, distance_cm, config=config, pos=pos, on_status=on_status, stop=stop
        )
    if on_status:
        on_status("He tube recovery: done, at %g cm" % nearest_distance(distance_cm))
    return pos


def move_for_distance(motor, distance_cm, config=None, pos=None, on_status=None, stop=None):
    """He in/out for a distance change (motor already homed)."""
    settings = he_tube_settings(config)
    if not settings["enabled"]:
        return pos
    if not _he_lock.acquire(blocking=False):
        raise RuntimeError("He tube is already busy")
    try:
        return apply_for_distance_cm(
            motor, distance_cm, config=config, pos=pos, on_status=on_status, stop=stop
        )
    finally:
        _he_lock.release()
