"""Working distance (2 cm / 17 cm), its ROI, and the stage start position, from the setup.

Setup keys (all optional; defaults below):
  "default_working_distance_cm": 2
  "stage_start_mm": {"x": 1, "y": -6}
  "roi_by_distance_cm": {"2":  {"rows": [120, 129], "cols": [236, 244]},
                         "17": {"rows": [122, 135], "cols": [240, 253]}}
  "find_sides_use_stage_limit_edge": false
  "AgBh_only": true
  "agbh_auto_poni": {"by_distance_cm": {"2": {…}, "17": {…}}}  # see agbh_20mm_poni.py
Rows and columns are inclusive pixel indices on the combined image
(PRIMARY columns 0-255, gap, SECONDARY).
"""

import ast

DISTANCES_CM = (2.0, 17.0)
DEFAULT_DISTANCE_CM = 2.0
DEFAULT_STAGE_START_MM = (1.0, -6.0)
DEFAULT_ROI = {
    2.0: {"rows": (120, 129), "cols": (236, 244)},
    17.0: {"rows": (122, 135), "cols": (240, 253)},
}


def _setup(config):
    return config if isinstance(config, dict) else {}


def nearest_distance(cm):
    try:
        value = float(cm)
    except (TypeError, ValueError):
        return DEFAULT_DISTANCE_CM
    return min(DISTANCES_CM, key=lambda d: abs(d - value))


def default_working_distance_cm(config=None):
    """Startup / fallback working distance from setup (default 2 cm)."""
    raw = _setup(config).get("default_working_distance_cm", DEFAULT_DISTANCE_CM)
    return nearest_distance(raw)


DEFAULT_MAP_EXPOSURE_S = 0.5
DEFAULT_MAP_INNER_PIXELS = 2


def map_exposure_s(config):
    """Exposure per map pixel (s), from map_exposure_s in the setup (default 0.5 s)."""
    try:
        value = float(_setup(config).get("map_exposure_s", DEFAULT_MAP_EXPOSURE_S))
    except (TypeError, ValueError):
        return DEFAULT_MAP_EXPOSURE_S
    return value if value > 0 else DEFAULT_MAP_EXPOSURE_S


def map_inner_pixels(config):
    """How many map pixels inside the found sides are left unscanned.

    Setup key map_inner_pixels, default 2. The dashed circle is this far inside the edge.
    """
    try:
        value = int(round(float(_setup(config).get("map_inner_pixels", DEFAULT_MAP_INNER_PIXELS))))
    except (TypeError, ValueError):
        return DEFAULT_MAP_INNER_PIXELS
    return value if value >= 0 else DEFAULT_MAP_INNER_PIXELS


def _as_bool(raw, default):
    if raw is None:
        return default
    if isinstance(raw, str):
        return raw.strip().lower() in ("1", "true", "yes", "on")
    return bool(raw)


# Technical container only. Sample maps still take their own background at the I0 cell.
AGBH_ONLY_SKIPPED_TYPES = ("DARK", "EMPTY", "BACKGROUND")


def agbh_only(config):
    """Skip DARK, Background and Empty in the technical container.

    Setup key AgBh_only, default True. AgBh is still measured. With both
    distances, Find sides runs at the first distance and that centre is reused.
    """
    return _as_bool(_setup(config).get("AgBh_only", True), True)


def required_technical_types(config):
    """Types the technical container must hold before it can be locked."""
    if agbh_only(config):
        return ["AGBH"]
    return ["AGBH", "DARK", "EMPTY", "BACKGROUND"]


def without_optional_technical_types(errors, config):
    """Drop a missing-DARK/EMPTY/BACKGROUND lock error when AgBh_only is on.

    AGBH stays required. Other errors are left as they are.
    """
    items = list(errors or [])
    if not agbh_only(config):
        return items
    optional = {name.upper() for name in AGBH_ONLY_SKIPPED_TYPES}
    prefix = "Missing required technical measurement types:"
    kept = []
    for err in items:
        text = str(err)
        if not text.startswith(prefix):
            kept.append(err)
            continue
        try:
            missing = ast.literal_eval(text.split(":", 1)[1].strip())
        except (SyntaxError, ValueError):
            kept.append(err)
            continue
        if not isinstance(missing, (list, tuple)):
            kept.append(err)
            continue
        still = [item for item in missing if str(item).upper() not in optional]
        if still:
            kept.append("%s %s" % (prefix, still))
    return kept


def find_sides_use_stage_limit_edge(config):
    """If True, a Find-sides edge that hits the stage limit becomes that limit as a straight edge.

    Setup key find_sides_use_stage_limit_edge, default False. Off: fail as before.
    On: e.g. bottom beyond -14 mm uses y = -14 for the whole side (flat bottom, curved top).
    """
    raw = _setup(config).get("find_sides_use_stage_limit_edge", False)
    if isinstance(raw, str):
        return raw.strip().lower() in ("1", "true", "yes", "on")
    return bool(raw)


def stage_start(config):
    """(x, y) in mm the stage goes to at startup."""
    block = _setup(config).get("stage_start_mm")
    x, y = DEFAULT_STAGE_START_MM
    if isinstance(block, dict):
        try:
            x = float(block.get("x", x))
            y = float(block.get("y", y))
        except (TypeError, ValueError):
            x, y = DEFAULT_STAGE_START_MM
    return x, y


CENTRE_MAX_OFFSET_MM = 5.0  # Background Find sides must stay this close to stage_start_mm


def centre_offset_mm(config, x_mm, y_mm):
    """Distance in mm from stage_start_mm to a found centre."""
    sx, sy = stage_start(config)
    return float(((float(x_mm) - sx) ** 2 + (float(y_mm) - sy) ** 2) ** 0.5), sx, sy


def save_roi_for_distance(owner, cm, roi):
    """Store a selected ROI (row0, row1, col0, col1; exclusive ends) for this distance.

    Updates the loaded config and the active setup file, so the next start uses it.
    Returns the file written, or None if only the loaded config was changed.
    """
    import json
    from pathlib import Path

    distance = nearest_distance(cm)
    r0, r1, c0, c1 = (int(v) for v in roi)
    entry = {"rows": [r0, r1 - 1], "cols": [c0, c1 - 1]}
    key = "%g" % distance

    def _put(config):
        table = config.get("roi_by_distance_cm")
        if not isinstance(table, dict):
            table = {}
        for old in list(table):
            try:
                if abs(float(old) - distance) < 0.01:
                    table.pop(old)
            except (TypeError, ValueError):
                continue
        table[key] = entry
        config["roi_by_distance_cm"] = table

    config = getattr(owner, "config", None)
    if isinstance(config, dict):
        _put(config)
    path = getattr(owner, "_active_config_path", None)
    if not path:
        return None
    path = Path(str(path))
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return None
    _put(data)
    text = json.dumps(data, indent=4) + "\n"
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)
    # Keep Setup restores local_overrides over app/setups every launch — mirror
    # ROI there or the next start wipes the selection.
    mirror = getattr(owner, "_mirror_setup_to_overrides", None)
    if callable(mirror) and path.parent.name == "setups":
        mirror(path, text)
    return path


def roi_for_distance(config, cm):
    """ROI as (row0, row1, col0, col1) with exclusive ends, for set_active_roi."""
    distance = nearest_distance(cm)
    rows, cols = DEFAULT_ROI[distance]["rows"], DEFAULT_ROI[distance]["cols"]
    table = _setup(config).get("roi_by_distance_cm")
    if isinstance(table, dict):
        entry = None
        for key, value in table.items():
            try:
                if abs(float(key) - distance) < 0.01:
                    entry = value
            except (TypeError, ValueError):
                continue
        if isinstance(entry, dict):
            try:
                rows = (int(entry["rows"][0]), int(entry["rows"][1]))
                cols = (int(entry["cols"][0]), int(entry["cols"][1]))
            except (KeyError, IndexError, TypeError, ValueError):
                rows, cols = DEFAULT_ROI[distance]["rows"], DEFAULT_ROI[distance]["cols"]
    r0, r1 = sorted(rows)
    c0, c1 = sorted(cols)
    return r0, r1 + 1, c0, c1 + 1
