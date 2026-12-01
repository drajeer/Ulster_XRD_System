"""Scan settings in difra/resources/config/scan_config.json (next to the setup files).

  "point_targets_percent": [40, 50, 60, 70, 80]
      One measurement point per entry. Each cell is used once.
  "point_target_tolerance_percent": 5
      Cells within this many T % of the target are candidates; of those, the one with
      the lowest |T - target| + standard deviation of T in its 3x3 kernel. If none is
      that close, the cell with the closest T % is used.
  "point_edge_margin_px": 1
      Points stay at least this many map pixels inside the mapped circle (0.1 mm inside the found edge).
  "point_min_distance_px": 1
      Two points stay at least this many map pixels apart (centre to centre).

The file is optional; missing or bad values fall back to the defaults here.

The point settings can also be set in the software (transmission map panel, "Points…").
Those are saved to %LOCALAPPDATA%\\Diffra\\scan_config_user.json, which overrides the
file above and is not touched by the launcher or by deploying new code.
"""

import json
import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)

USER_CONFIG_PATH = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "Diffra" / "scan_config_user.json"
USER_KEYS = ("point_targets_percent", "point_target_tolerance_percent", "point_edge_margin_px", "point_min_distance_px")

DEFAULT_POINT_TARGETS = (40.0, 50.0, 60.0, 70.0, 80.0)
DEFAULT_TARGET_TOLERANCE = 5.0
DEFAULT_EDGE_MARGIN_PX = 1.0
DEFAULT_MIN_DISTANCE_PX = 1.0
DEFAULT_SWEEP_MM = 4.0
DEFAULT_SIDES_EXPOSURE_S = 0.1
DEFAULT_SWEEP_SPEED_FRACTION = 1.0
SCAN_CONFIG_PATH = Path(__file__).resolve().parents[3] / "resources" / "config" / "scan_config.json"


def _read_json(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception:
        logger.warning("Could not read %s; using defaults", path, exc_info=True)
        return {}


def load_scan_config(path=None):
    """scan_config.json, with the settings saved from the software on top (default path only)."""
    if path:
        return _read_json(path)
    data = _read_json(SCAN_CONFIG_PATH)
    user = _read_json(USER_CONFIG_PATH)
    data.update({key: user[key] for key in USER_KEYS if key in user})
    return data


def save_point_settings(targets, tolerance, margin_px, min_distance_px=DEFAULT_MIN_DISTANCE_PX):
    """Save the point protocol set in the software; returns the file written."""
    targets = [float(t) for t in targets]
    if not targets:
        raise ValueError("at least one target T % is needed")
    if any(not 0.0 <= t <= 100.0 for t in targets):
        raise ValueError("targets must be between 0 and 100 %")
    user = _read_json(USER_CONFIG_PATH)
    user["point_targets_percent"] = [int(t) if t == int(t) else t for t in targets]
    user["point_target_tolerance_percent"] = min(max(float(tolerance), 0.0), 100.0)
    user["point_edge_margin_px"] = min(max(float(margin_px), 0.0), 20.0)
    user["point_min_distance_px"] = min(max(float(min_distance_px), 0.0), 50.0)
    USER_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    USER_CONFIG_PATH.write_text(json.dumps(user, indent=4), encoding="utf-8")
    return USER_CONFIG_PATH


def _number(key, default, lo, hi, path=None):
    try:
        value = float(load_scan_config(path).get(key, default))
    except (TypeError, ValueError):
        return default
    return min(max(value, lo), hi)


def sides_use_sweep(path=None):
    """Find sides: sweep to each edge first (True) or only 1 mm steps then halving (False, default)."""
    value = load_scan_config(path).get("find_sides_use_sweep", False)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def sides_exposure_s(path=None):
    """Find sides: exposure per probe (s), beamstop out; independent of the map exposure."""
    return _number("find_sides_exposure_s", DEFAULT_SIDES_EXPOSURE_S, 0.01, 10.0, path)


def sides_sweep_mm(path=None):
    """Find sides: how far one sweep goes looking for an edge."""
    return _number("find_sides_sweep_mm", DEFAULT_SWEEP_MM, 0.5, 14.0, path)


def sides_sweep_speed_fraction(path=None):
    """Find sides: sweep speed as a share of the stage's normal speed (1 = unchanged)."""
    return _number("find_sides_sweep_speed_fraction", DEFAULT_SWEEP_SPEED_FRACTION, 0.01, 1.0, path)


def point_target_tolerance(path=None):
    """T % either side of a target that counts as a candidate for that point."""
    return _number("point_target_tolerance_percent", DEFAULT_TARGET_TOLERANCE, 0.0, 100.0, path)


def point_edge_margin_px(path=None):
    """Map pixels a point must stay inside the mapped circle (0.1 mm inside the found edge)."""
    return _number("point_edge_margin_px", DEFAULT_EDGE_MARGIN_PX, 0.0, 20.0, path)


def point_min_distance_px(path=None):
    """Minimum centre-to-centre distance between points, in map pixels."""
    return _number("point_min_distance_px", DEFAULT_MIN_DISTANCE_PX, 0.0, 50.0, path)


def point_targets(path=None):
    """Target T % for each measurement point."""
    raw = load_scan_config(path).get("point_targets_percent")
    try:
        targets = [float(value) for value in raw]
    except (TypeError, ValueError):
        targets = []
    return targets or list(DEFAULT_POINT_TARGETS)
