"""Which background BG correction uses: from the map (default) or the technical BACKGROUND.

Setup keys:
  "background_source": "map" | "technical"   (default "map")
  "map_background_seconds": 60                (default: sample_point_seconds, else 60)

"map", as in the Sept_26 stage GUI: after a sample's map, the stage goes to the map's
I0 cell (the most open part of that sample's aperture) and a background is collected
there with the beamstop out, time-normalized (counts/s). That sample's points are then
corrected with it. Its own T (T at the I0 cell) is kept, so the subtraction uses
T_point / T_bg-cell: with I0 from the map that cell is 100 %, with I0 from the
Background slot it is whatever the map measured there.

"technical", or no map background yet: the technical BACKGROUND (T scale 1).
"""

import logging

logger = logging.getLogger(__name__)

DEFAULT_SOURCE = "map"


def background_source(config):
    value = str((config or {}).get("background_source", DEFAULT_SOURCE) if isinstance(config, dict) else DEFAULT_SOURCE)
    value = value.strip().lower()
    return value if value in ("map", "technical") else DEFAULT_SOURCE


def map_background_seconds(config):
    config = config if isinstance(config, dict) else {}
    for key in ("map_background_seconds", "sample_point_seconds"):
        try:
            value = float(config.get(key))
        except (TypeError, ValueError):
            continue
        if value > 0:
            return value
    return 60.0


def active_background(owner):
    """(rate image counts/s or None, T of the background spot as a fraction, label).

    Uses the map background when the setup asks for it and one exists for the current
    map; otherwise the technical BACKGROUND.
    """
    config = getattr(owner, "config", None)
    panel = getattr(owner, "transmission_map_window", None)
    if background_source(config) == "map":
        bg = getattr(panel, "map_bg", None) if panel is not None else None
        if bg and bg.get("rate") is not None:
            t_bg = bg.get("t_fraction")
            t_bg = float(t_bg) if t_bg and t_bg > 0 else 1.0
            return bg["rate"], t_bg, "map I0 cell X %.2f Y %.2f (%g s)" % (bg["x_mm"], bg["y_mm"], bg["seconds"])
    getter = getattr(owner, "technical_background_rate", None)
    if callable(getter):
        try:
            image = getter()
        except Exception:
            logger.debug("Technical background lookup failed", exc_info=True)
            image = None
        if image is not None:
            return image, 1.0, "technical BACKGROUND"
    return None, 1.0, ""
