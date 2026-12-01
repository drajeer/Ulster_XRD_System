"""Stage and detector helpers for the transmission map.

Map motion uses the stage-GUI channels: X = 1, Y = 2.
"""

import logging
import threading
import time

import numpy as np

from difra.gui.main_window_ext.technical.bad_pixel_mask import (
    combine_gap_px,
    combined_bad_mask,
)

logger = logging.getLogger(__name__)
_capture_lock = threading.Lock()
_active_roi = None
# Acquisitions longer than this are taken in short groups so the real time per
# frame can be measured and a countdown shown. Shorter ones stay one grab.
COUNTDOWN_MIN_S = 10.0
_CHUNK_EXPOSURE_S = 1.0
_frame_wall_s = None  # last measured wall-clock seconds per frame


def measured_frame_wall_s():
    """Wall-clock seconds per frame from the latest long acquisition, or None."""
    return _frame_wall_s


def note_frame_wall(seconds_per_frame):
    global _frame_wall_s
    try:
        seconds_per_frame = float(seconds_per_frame)
    except (TypeError, ValueError):
        return
    if seconds_per_frame > 0:
        _frame_wall_s = seconds_per_frame


def format_left(seconds):
    seconds = int(max(0, round(float(seconds))))
    if seconds < 60:
        return "%d s left" % seconds
    return "%d min %02d s left" % (seconds // 60, seconds % 60)


def frame_progress_text(title, done, total, per, marked, now=None):
    """Countdown line. Before the first frames return, it only shows that timing has started."""
    now = time.time() if now is None else now
    waited = max(0.0, now - float(marked))
    total = max(int(total), 1)
    done = max(int(done), 0)
    if done <= 0:
        return "%s: measuring frame time, 0/%d frames, %.0f s" % (title, total, waited)
    left = max(0.0, (total - done) * float(per) - waited)
    return "%s: %d/%d frames, %.3f s/frame, %s" % (title, done, total, float(per), format_left(left))


def expected_wall_s(owner, exposure_s):
    """(wall seconds, measured s/frame or None) for an exposure.

    A long exposure uses the measured time per frame when one has been seen.
    """
    exposure_s = max(float(exposure_s), 0.001)
    frames, frame_s = _frame_split(owner, exposure_s)
    per = measured_frame_wall_s()
    if per and frames * frame_s > COUNTDOWN_MIN_S:
        return frames * per, per
    return exposure_s, None


def set_active_roi(roi):
    """Rows and columns to sum. None means the full frame."""
    global _active_roi
    _active_roi = None if roi is None else tuple(int(v) for v in roi)

STAGE_MIN_MM = -14.0  # same as the setup stage limits_mm (the server rejects anything beyond)
STAGE_MAX_MM = 14.0
BEAMSTOP_PORT = "COM6"


def beamstop_port():
    """COM port for the beamstop servo. Setup key beamstop_port overrides COM6."""
    return BEAMSTOP_PORT


def set_beamstop_port(port):
    """Remember the beamstop port for this process and for USB-reset recovery."""
    global BEAMSTOP_PORT
    text = str(port or "").strip().upper()
    if not text:
        return BEAMSTOP_PORT
    BEAMSTOP_PORT = text
    try:
        from difra.gui.main_window_ext.technical.com_port_reset import allow_reset_port

        allow_reset_port(text)
    except Exception:
        pass
    return BEAMSTOP_PORT


BEAMSTOP_BAUD = 9600
BEAMSTOP_OUT_DEG = 0
BEAMSTOP_IN_DEG = 105  # setup beamstop_in_deg overrides; Detector spinbox default
BEAMSTOP_SETTLE_S = 2.5          # park and manual moves; the check polls instead of this
BEAMSTOP_FIRST_CHECK_S = 1.0     # first frame this long after the command
BEAMSTOP_WINDOW_S = 5.0          # then resend; the servo has this long to arrive
BEAMSTOP_GIVE_UP_S = 300.0       # then this sample is left and tried again at the end
BEAMSTOP_ATTEN_MAX = 0.2
BEAMSTOP_OUT_MIN_GAIN = 10.0
_beamstop_lock = threading.Lock()
_beamstop_ser = None


def _client(owner):
    return getattr(owner, "hardware_client", None)


def _stage(owner):
    """Local Kinesis controller, when this process owns the stage."""
    hardware = getattr(owner, "hardware_controller", None)
    stage = getattr(hardware, "stage_controller", None) if hardware is not None else None
    if stage is not None:
        return stage
    stage = getattr(owner, "stage_controller", None)
    if stage is not None:
        return stage
    client = _client(owner)
    return getattr(client, "stage_controller", None) if client is not None else None


def _with_gui_channels(stage, fn):
    old = (getattr(stage, "x_chan", 2), getattr(stage, "y_chan", 1))
    if hasattr(stage, "x_chan"):
        stage.x_chan = 1
        stage.y_chan = 2
    try:
        return fn()
    finally:
        if hasattr(stage, "x_chan"):
            stage.x_chan, stage.y_chan = old


def _move_through_client(owner, x_mm, y_mm):
    """Map X/Y are stage-GUI axes (channel 1 / channel 2).

    Live Diffra keeps the Kinesis defaults swapped (x_chan=2, y_chan=1) inside
    the gRPC server, so a map X move is sent as the server Y axis.
    """
    client = _client(owner)
    if client is None or not hasattr(client, "move_to"):
        raise RuntimeError("No stage controller")
    client.move_to(y_mm, axis="x", timeout_s=45)
    client.move_to(x_mm, axis="y", timeout_s=45)


def move_xy(owner, x_mm, y_mm):
    x_mm = float(np.clip(x_mm, STAGE_MIN_MM, STAGE_MAX_MM))
    y_mm = float(np.clip(y_mm, STAGE_MIN_MM, STAGE_MAX_MM))
    try:
        stage = _stage(owner)
        if stage is not None and hasattr(stage, "move_stage"):
            _with_gui_channels(stage, lambda: stage.move_stage(x_mm, y_mm))
            return x_mm, y_mm
        _move_through_client(owner, x_mm, y_mm)
        return x_mm, y_mm
    except Exception as exc:
        text = str(exc)
        marker = "Stage move timed out after retries"
        if marker in text:
            line = text[text.find(marker):].splitlines()[0].strip().rstrip(">")
            raise RuntimeError(line) from exc
        if "DEADLINE_EXCEEDED" in text or "Deadline Exceeded" in text:
            raise RuntimeError(
                "Stage move timed out after retries at X=%.3f Y=%.3f" % (x_mm, y_mm)
            ) from exc
        raise


def _grpc_client(owner):
    client = _client(owner)
    return getattr(client, "_grpc", None) or client


def sweep_to(owner, x_mm, y_mm, axis, speed_fraction=1.0, timeout_s=60.0):
    """One move along a map axis ('x' or 'y') that stop_stage ends where it is.

    Blocks until the move ends (arrived or stopped) and returns the stage X, Y.
    Map X/Y are the stage-GUI axes; the server's axes are swapped (see _move_through_client).
    """
    x_mm = float(np.clip(x_mm, STAGE_MIN_MM, STAGE_MAX_MM))
    y_mm = float(np.clip(y_mm, STAGE_MIN_MM, STAGE_MAX_MM))
    fraction = float(min(max(speed_fraction, 0.01), 1.0))
    stage = _stage(owner)
    if stage is not None and hasattr(stage, "move_stage"):
        _with_gui_channels(stage, lambda: stage.move_stage(x_mm, y_mm, sweep=fraction))
        return read_xy(owner)
    client = _grpc_client(owner)
    motion = getattr(client, "_motion", None)
    if motion is None:
        raise RuntimeError("Sweep moves need the gRPC hardware client")
    from difra.hardware.hardware_client_grpc import _command_context, hub_pb2

    server_axis = "y" if axis == "x" else "x"
    target = x_mm if axis == "x" else y_mm
    motion.MoveTo(
        hub_pb2.MoveToRequest(
            ctx=_command_context(
                getattr(client, "_user", "difra_gui"),
                "move_to axis:%s sweep=%.3f" % (server_axis, fraction),
            ),
            position_mm=target,
        ),
        timeout=float(timeout_s),
    )
    return read_xy(owner)


def home_axis(owner, axis, timeout_s=45.0):
    """Home one map axis ('x' or 'y'); the other stays where it is. Returns stage X, Y.

    Map X is channel 1 and map Y channel 2; the gRPC server's axes are swapped
    (its 'y' is channel 1), as for moves.
    """
    axis = str(axis).strip().lower()
    if axis not in ("x", "y"):
        raise ValueError("Home axis must be 'x' or 'y'")
    stage = _stage(owner)
    if stage is not None and hasattr(stage, "home_stage"):
        _with_gui_channels(stage, lambda: stage.home_stage(timeout_s=timeout_s, axis=axis))
        return read_xy(owner)
    client = _grpc_client(owner)
    motion = getattr(client, "_motion", None)
    if motion is None:
        raise RuntimeError("Single-axis home needs the gRPC hardware client")
    from difra.hardware.hardware_client_grpc import _command_context, hub_pb2

    server_axis = "y" if axis == "x" else "x"
    motion.Home(
        hub_pb2.HomeRequest(
            ctx=_command_context(getattr(client, "_user", "difra_gui"), "home axis:%s" % server_axis)
        ),
        timeout=float(timeout_s),
    )
    return read_xy(owner)


def enable_axis(owner, axis, timeout_s=10.0):
    """Switch one map axis's drive on ('x' or 'y'). Returns True/None (enabled / unknown).

    Map X is channel 1 and map Y channel 2; the gRPC server's axes are swapped.
    """
    axis = str(axis).strip().lower()
    if axis not in ("x", "y"):
        raise ValueError("Enable axis must be 'x' or 'y'")
    stage = _stage(owner)
    if stage is not None and hasattr(stage, "enable_axis"):
        return _with_gui_channels(stage, lambda: stage.enable_axis(axis))
    client = _grpc_client(owner)
    motion = getattr(client, "_motion", None)
    if motion is None:
        raise RuntimeError("Enable needs the gRPC hardware client")
    from difra.hardware.hardware_client_grpc import _command_context, hub_pb2

    server_axis = "y" if axis == "x" else "x"
    motion.Stop(
        hub_pb2.StopRequest(
            ctx=_command_context(getattr(client, "_user", "difra_gui"), "enable axis:%s" % server_axis)
        ),
        timeout=float(timeout_s),
    )
    return True


def read_xy(owner):
    stage = _stage(owner)
    if stage is not None and hasattr(stage, "get_xy_position"):
        pos = _with_gui_channels(stage, stage.get_xy_position)
        return float(pos[0]), float(pos[1])
    client = _client(owner)
    if client is None or not hasattr(client, "get_xy_position"):
        raise RuntimeError("No stage controller")
    server_x, server_y = client.get_xy_position()
    return float(server_y), float(server_x)


def stop_stage(owner):
    stage = _stage(owner)
    if stage is not None:
        stop = getattr(stage, "stop_motion", None) or getattr(stage, "emergency_stop", None)
        if callable(stop):
            try:
                stop()
            except Exception:
                pass
            return
    client = _client(owner)
    stop = getattr(client, "stop_motion", None) if client is not None else None
    if callable(stop):
        try:
            stop()
        except Exception:
            pass


def _as_frame(data, source):
    frame = np.asarray(data, dtype=np.float64)
    if frame.ndim != 2 or frame.size == 0:
        raise RuntimeError("PRIMARY frame from %s is not a 2D image" % source)
    return frame


def grab_primary(owner, seconds, on_progress=None, stop=None):
    """PRIMARY+SECONDARY frame held in memory, like the stage GUI. Nothing is saved."""
    seconds = max(float(seconds), 0.001)
    if not getattr(owner, "hardware_initialized", True):
        raise RuntimeError("Detectors are not initialized. Initialize hardware first.")
    with _capture_lock:
        return _grab_primary_locked(owner, seconds, on_progress=on_progress, stop=stop)


def _sidecar(alias):
    from difra.hardware.detector_pixet_sidecar_controller import (
        PixetSidecarDetectorController,
    )

    return PixetSidecarDetectorController(alias)


def _sidecar_frame(alias, seconds, frames=1):
    """One frame straight from the Pixet sidecar, in memory (frames > 1: their sum)."""
    import base64

    frames = max(int(frames), 1)
    sidecar = _sidecar(alias)
    timeout_s = max(10.0, seconds * frames + 0.05 * frames + 10.0)  # + readout gap per frame
    args = {"alias": alias, "exposure_s": float(seconds), "frames": frames}
    try:
        result = sidecar._rpc("grab_frame", args, timeout_s=timeout_s)
    except Exception as exc:
        if "Unknown command" not in str(exc) or frames > 1:
            raise
        # Sidecar from before grab_frame: preview path, temp file deleted by the sidecar.
        result = sidecar._rpc("capture_frame", args, timeout_s=timeout_s)
        frame = (result or {}).get("frame")
        if frame is None:
            raise RuntimeError("%s capture failed" % alias)
        return _as_frame(frame, alias)
    raw = base64.b64decode((result or {})["data_b64"])
    data = np.frombuffer(raw, dtype=np.float64).reshape(int(result["height"]), int(result["width"]))
    return _as_frame(data.copy(), alias)


def grab_chips(owner, seconds, frames=1, on_progress=None, stop=None):
    """PRIMARY and SECONDARY, each the sum of `frames` frames of `seconds`, in memory.

    Longer than COUNTDOWN_MIN_S, the frames are taken in short groups. Each group
    is timed, and on_progress(done, total, seconds_per_frame, remaining_s) is called
    so a countdown can follow the real time per frame. stop() True between groups
    raises RuntimeError("stopped").
    """
    seconds = max(float(seconds), 0.001)
    frames = max(int(frames), 1)
    if not getattr(owner, "hardware_initialized", True):
        raise RuntimeError("Detectors are not initialized. Initialize hardware first.")
    with _capture_lock:
        return _summed_pair(seconds, frames, on_progress=on_progress, stop=stop)


def _grab_pair(seconds, frames):
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=2) as pool:
        left = pool.submit(_sidecar_frame, "PRIMARY", seconds, frames)
        right = pool.submit(_sidecar_frame, "SECONDARY", seconds, frames)
        return left.result(), right.result()


def _summed_pair(seconds, frames, on_progress=None, stop=None):
    """Sum of `frames` frames. The caller holds _capture_lock."""
    frames = max(int(frames), 1)
    seconds = max(float(seconds), 0.001)
    if frames * seconds <= COUNTDOWN_MIN_S:
        return _grab_pair(seconds, frames)
    chunk = max(1, int(round(_CHUNK_EXPOSURE_S / seconds)))
    left_sum = None
    right_sum = None
    done = 0
    started = time.perf_counter()
    guess = measured_frame_wall_s() or seconds
    if on_progress is not None:
        on_progress(0, frames, guess, frames * guess)
    while done < frames:
        if callable(stop) and stop():
            raise RuntimeError("stopped")
        n = min(chunk, frames - done)
        left, right = _grab_pair(seconds, n)
        left_sum = left if left_sum is None else left_sum + left
        right_sum = right if right_sum is None else right_sum + right
        done += n
        per = (time.perf_counter() - started) / done
        note_frame_wall(per)
        if on_progress is not None:
            on_progress(done, frames, per, (frames - done) * per)
    return left_sum, right_sum


def _frame_split(owner, seconds):
    """(frames, frame seconds): exposures longer than setup frame_time_s (0.1 s) are
    summed frames of that length, so bright pixels never hit the per-frame counter limit."""
    try:
        frame_s = float(((getattr(owner, "config", None) or {}).get("frame_time_s", 0.1)))
    except (TypeError, ValueError):
        frame_s = 0.1
    if not frame_s > 0:
        frame_s = 0.1
    if seconds <= frame_s * 1.0001:
        return 1, seconds
    return max(1, int(round(seconds / frame_s))), frame_s


def _grab_primary_locked(owner, seconds, on_progress=None, stop=None):
    frames, frame_s = _frame_split(owner, seconds)
    left, right = _summed_pair(frame_s, frames, on_progress=on_progress, stop=stop)
    frame = _combine_chips(left, right)
    logger.debug(
        "Detector frame PRIMARY+SECONDARY shape=%s sum=%.1f",
        frame.shape,
        float(np.nansum(frame)),
    )
    return frame


def _combine_chips(left, right, gap=None):
    """PRIMARY on the left, SECONDARY on the right, gap from the setup (detector_gap_px)."""
    if gap is None:
        gap = combine_gap_px()
    height = max(left.shape[0], right.shape[0])

    def _pad(image):
        if image.shape[0] >= height:
            return image
        return np.pad(image, ((0, height - image.shape[0]), (0, 0)), mode="constant")

    left = _pad(np.asarray(left, dtype=np.float64))
    right = _pad(np.asarray(right, dtype=np.float64))
    spacer = np.zeros((height, int(gap)), dtype=np.float64)
    return np.hstack([left, spacer, right])


def frame_sums(image):
    """Sum the selected ROI, or the full frame. Bad pixels are left out."""
    data = np.asarray(image, dtype=np.float64)
    finite = np.isfinite(data)
    mask = combined_bad_mask()
    if mask is not None:
        bad = np.zeros(data.shape[:2], dtype=bool)
        height = min(bad.shape[0], mask.shape[0])
        width = min(bad.shape[1], mask.shape[1])
        bad[:height, :width] = mask[:height, :width]
        finite = finite & ~bad
    rows, cols = data.shape[:2]
    if _active_roi is not None:
        r0, r1, c0, c1 = _active_roi
        r0 = max(0, min(rows, int(r0)))
        r1 = max(0, min(rows, int(r1)))
        c0 = max(0, min(cols, int(c0)))
        c1 = max(0, min(cols, int(c1)))
        inside = np.zeros((rows, cols), dtype=bool)
        if r1 > r0 and c1 > c0:
            inside[r0:r1, c0:c1] = True
        roi_pix = finite & inside
        outside_pix = finite & ~inside
    else:
        roi_pix = finite
        yy, xx = np.indices((rows, cols))
        radius = 0.25 * min(rows, cols)
        outside_disk = (xx - (cols - 1) / 2.0) ** 2 + (yy - (rows - 1) / 2.0) ** 2 > radius ** 2
        outside_pix = finite & outside_disk
    roi = float(np.sum(data[roi_pix])) if np.any(roi_pix) else 0.0
    outside = float(np.sum(data[outside_pix])) if np.any(outside_pix) else 0.0
    return roi, outside


def _beamstop_close():
    global _beamstop_ser
    ser = _beamstop_ser
    _beamstop_ser = None
    if ser is not None:
        try:
            ser.close()
        except Exception:
            pass


def _beamstop_open(force_reopen=False, on_status=None, allow_reset=True):
    global _beamstop_ser
    import serial

    if force_reopen:
        _beamstop_close()
    if _beamstop_ser is not None:
        try:
            if _beamstop_ser.is_open:
                return _beamstop_ser
        except Exception:
            pass
        _beamstop_close()
    last_exc = None
    for attempt in range(1, 4):
        try:
            ser = serial.Serial()
            ser.port = beamstop_port()
            ser.baudrate = BEAMSTOP_BAUD
            ser.timeout = 1.0
            ser.write_timeout = 2.0
            try:
                ser.dtr = False
                ser.rts = False
            except Exception:
                pass
            ser.open()
            time.sleep(2.0 if attempt == 1 else 1.0)
            try:
                ser.reset_input_buffer()
                ser.reset_output_buffer()
            except Exception:
                pass
            ser.write(b"\n")
            ser.flush()
            _beamstop_ser = ser
            return ser
        except Exception as exc:
            last_exc = exc
            _beamstop_close()
            time.sleep(0.4 * attempt)
    if allow_reset:
        from difra.gui.main_window_ext.technical.com_port_reset import (
            reset_com_port,
            should_reset,
        )

        if should_reset(beamstop_port()):
            logger.warning(
                "Opening %s failed (%s). Restarting that USB device.",
                beamstop_port(),
                last_exc,
            )
            ok, detail = reset_com_port(beamstop_port(), on_status=on_status)
            if ok:
                return _beamstop_open(
                    force_reopen=True,
                    on_status=on_status,
                    allow_reset=False,
                )
            raise RuntimeError(
                "Cannot open beamstop on %s: %s. Restarting the USB device failed: %s"
                % (beamstop_port(), last_exc, detail)
            )
    raise RuntimeError(
        "Cannot open beamstop on %s: %s. Close anything else using that port, then retry."
        % (beamstop_port(), last_exc)
    )


class BeamstopNotConfirmed(RuntimeError):
    """The beam still did not match the command after BEAMSTOP_GIVE_UP_S."""


def beamstop_move(angle, settle_s=None, on_status=None):
    """Command the COM6 servo and wait for it to settle.

    settle_s=0 returns as soon as the command is written. The beamstop check uses
    that and takes its own frames. Other callers keep the 2.5 s settle.
    """
    angle = int(max(0, min(180, round(float(angle)))))
    payload = ("%d\n" % angle).encode("ascii")
    last_exc = None
    with _beamstop_lock:
        for attempt in range(1, 4):
            try:
                ser = _beamstop_open(
                    force_reopen=(attempt > 1),
                    on_status=on_status,
                    allow_reset=(attempt == 1),
                )
                ser.write(payload)
                ser.flush()
                last_exc = None
                break
            except Exception as exc:
                last_exc = exc
                _beamstop_close()
                time.sleep(0.5 * attempt)
    if last_exc is not None:
        raise RuntimeError(
            "Beamstop move to %d° failed on %s: %s" % (angle, beamstop_port(), last_exc)
        )
    logger.info("Beamstop commanded to %d° on %s", angle, beamstop_port())
    wait = BEAMSTOP_SETTLE_S if settle_s is None else float(settle_s)
    if wait > 0:
        time.sleep(wait)
    return angle


def beamstop_in_deg(config=None):
    """Beamstop 'in' angle (deg). Setup key beamstop_in_deg, default BEAMSTOP_IN_DEG."""
    raw = BEAMSTOP_IN_DEG
    if isinstance(config, dict) and "beamstop_in_deg" in config:
        raw = config.get("beamstop_in_deg")
    try:
        angle = int(round(float(raw)))
    except (TypeError, ValueError):
        angle = BEAMSTOP_IN_DEG
    return int(max(0, min(180, angle)))


def beamstop_in(angle=None, config=None):
    if angle is None:
        angle = beamstop_in_deg(config)
    return beamstop_move(angle)


def _stop_requested(stop):
    return stop is not None and bool(stop())


def _wait_until(when, stop):
    while True:
        if _stop_requested(stop):
            raise RuntimeError("Map stopped")
        left = when - time.monotonic()
        if left <= 0:
            return
        time.sleep(min(left, 0.2))


def _park_beamstop_out(on_state):
    try:
        beamstop_move(BEAMSTOP_OUT_DEG)
        if on_state is not None:
            on_state(False, BEAMSTOP_OUT_DEG)
    except Exception:
        logger.exception("Beamstop park after a failed check did not complete")


def _poll_beamstop(owner, angle, seconds, report, on_frame, on_state, in_beam, accept, describe, label, stop):
    """Command `angle`, frame from 1 s, keep framing until 15 s, then send again.

    Every frame uses `seconds`, the same exposure as the reference, so the ROI
    sums can be compared directly. `accept(roi_sum)` says the move has arrived.
    After BEAMSTOP_GIVE_UP_S the stop is parked out and BeamstopNotConfirmed is raised.
    """
    seconds = max(float(seconds), 0.001)
    deadline = time.monotonic() + BEAMSTOP_GIVE_UP_S
    last_sum = None
    last_detail = ""
    sends = 0
    while True:
        if _stop_requested(stop):
            raise RuntimeError("Map stopped")
        if time.monotonic() >= deadline:
            _park_beamstop_out(on_state)
            shown = -1.0 if last_sum is None else float(last_sum)
            raise BeamstopNotConfirmed(
                "Beamstop not confirmed at %d° after %.0f s (%d commands, last ROI %.1f). %s Check %s."
                % (angle, BEAMSTOP_GIVE_UP_S, sends, shown, last_detail, beamstop_port())
            )
        sends += 1
        report(
            "Beamstop: command %d° (send %d), first frame at %.0f s, resend at %.0f s…"
            % (angle, sends, BEAMSTOP_FIRST_CHECK_S, BEAMSTOP_WINDOW_S)
        )
        beamstop_move(angle, settle_s=0)
        sent_at = time.monotonic()
        if on_state is not None:
            on_state(in_beam, angle)
        window_end = sent_at + BEAMSTOP_WINDOW_S
        _wait_until(sent_at + BEAMSTOP_FIRST_CHECK_S, stop)
        passed = False
        frame = None
        while time.monotonic() < window_end and time.monotonic() < deadline:
            if _stop_requested(stop):
                raise RuntimeError("Map stopped")
            frame = grab_primary(owner, seconds)
            roi_sum, _outside = frame_sums(frame)
            last_sum = float(roi_sum)
            last_detail = describe(last_sum)
            if on_frame is not None:
                on_frame(frame, label)
            if accept(last_sum):
                passed = True
                break
            left = max(window_end - time.monotonic(), 0.0)
            report("Beamstop %d°: %s (%.0f s left before resend)" % (angle, last_detail, left))
        if passed:
            return frame, last_sum
        logger.info(
            "Beamstop %d° not confirmed within %.0f s (%s); sending again",
            angle,
            BEAMSTOP_WINDOW_S,
            last_detail,
        )
        report(
            "Beamstop %d° not confirmed within %.0f s (%s) — sending again"
            % (angle, BEAMSTOP_WINDOW_S, last_detail)
        )


def verify_beamstop(owner, seconds, report, on_frame=None, in_deg=None, on_state=None, stop=None):
    """Open beam, then stop in (ROI ≤ 20%), then stop out (ROI ≥ 10×), then back in.

    Each move is framed from 1 s and given 15 s to arrive before the angle is sent
    again. The same exposure is used for every frame. Still unconfirmed after
    300 s raises BeamstopNotConfirmed and leaves the stop out.
    """
    in_angle = BEAMSTOP_IN_DEG if in_deg is None else int(max(0, min(180, round(float(in_deg)))))
    seconds = max(float(seconds), 0.01)

    def _in_accept(reference):
        def accept(roi):
            return reference > 0 and roi <= BEAMSTOP_ATTEN_MAX * reference

        def describe(roi):
            ratio = roi / reference if reference > 0 else float("inf")
            return "ROI %.1f (%.0f%% of open %.1f); need ≤ %.0f%%" % (
                roi,
                100.0 * ratio,
                reference,
                100.0 * BEAMSTOP_ATTEN_MAX,
            )

        return accept, describe

    open_frame, sum_open = _poll_beamstop(
        owner,
        BEAMSTOP_OUT_DEG,
        seconds,
        report,
        on_frame,
        on_state,
        False,
        lambda roi: roi > 0,
        lambda roi: "open ROI %.1f (need beam in the ROI)" % roi,
        "beamstop OUT",
        stop,
    )
    report("Beamstop check: open ROI=%.1f" % sum_open)
    accept_in, describe_in = _in_accept(sum_open)
    _in_frame, sum_in = _poll_beamstop(
        owner,
        in_angle,
        seconds,
        report,
        on_frame,
        on_state,
        True,
        accept_in,
        describe_in,
        "beamstop IN",
        stop,
    )
    ratio = sum_in / sum_open if sum_open > 0 else float("inf")
    report(
        "Beamstop in OK at %d° — open ROI=%.1f → in ROI=%.1f (%.2f×, need ≤ %.2f×)."
        % (in_angle, sum_open, sum_in, ratio, BEAMSTOP_ATTEN_MAX)
    )

    def accept_out(roi):
        gain = (roi / sum_in) if sum_in > 0 else (float("inf") if roi > 0 else 0.0)
        return gain >= BEAMSTOP_OUT_MIN_GAIN

    def describe_out(roi):
        gain = (roi / sum_in) if sum_in > 0 else (float("inf") if roi > 0 else 0.0)
        return "ROI %.1f (%.2f× the in-beam %.1f); need ≥ %.0f×" % (
            roi,
            gain,
            sum_in,
            BEAMSTOP_OUT_MIN_GAIN,
        )

    _out_frame, sum_out = _poll_beamstop(
        owner,
        BEAMSTOP_OUT_DEG,
        seconds,
        report,
        on_frame,
        on_state,
        False,
        accept_out,
        describe_out,
        "beamstop OUT",
        stop,
    )
    gain = (sum_out / sum_in) if sum_in > 0 else (float("inf") if sum_out > 0 else 0.0)
    report(
        "Beamstop out OK — in ROI=%.1f → out ROI=%.1f (%.2f×, need ≥ %.0f×)."
        % (sum_in, sum_out, gain, BEAMSTOP_OUT_MIN_GAIN)
    )
    accept_back, describe_back = _in_accept(sum_out)
    _back_frame, sum_back = _poll_beamstop(
        owner,
        in_angle,
        seconds,
        report,
        on_frame,
        on_state,
        True,
        accept_back,
        describe_back,
        "beamstop IN",
        stop,
    )
    back_ratio = sum_back / sum_out if sum_out > 0 else float("inf")
    report(
        "Beamstop OK — back in at %d° (out ROI=%.1f → in ROI=%.1f, %.2f×, need ≤ %.2f×)."
        % (in_angle, sum_out, sum_back, back_ratio, BEAMSTOP_ATTEN_MAX)
    )
    return sum_open, sum_in
