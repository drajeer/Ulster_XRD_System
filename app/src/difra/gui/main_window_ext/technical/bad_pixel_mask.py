"""Bad-pixel masks: one 256x256 mask per detector, pixels greater than 0 are bad.

Bad pixels are drawn black and left out of I(q) and ROI sums.

Per-detector masks (used when present):
  difra/resources/masks/<detector id>.tiff, e.g. H04_W0308.tiff for H04-W0308.
  The detector id comes from the setup's detectors list (alias PRIMARY / SECONDARY).
  These files come from Pixet, whose rows run the other way round from Diffra's
  frames, so they are flipped upside down on loading (setup bad_pixel_mask_flip_rows,
  default true; checked against the hot pixels in real SECONDARY frames).

Fallback: bad_pixel_mask.tiff next to this file, the older combined image
(PRIMARY, a 44-pixel gap, SECONDARY) from the stage GUI.

The gap drawn between the detectors is a setup setting (detector_gap_px,
default 43); the combined mask is rebuilt from the per-detector masks to fit.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np

CHIP_PX = 256
# Layout of the old combined bad_pixel_mask.tiff (fixed by that file, not the setup).
MASK_FILE_GAP_PX = 44
DEFAULT_GAP_PX = 43
# Kept for old imports; use combine_gap_px() for the current setting.
COMBINE_GAP_PX = DEFAULT_GAP_PX
MASK_DIR = Path(__file__).resolve().parents[3] / "resources" / "masks"

_GAP = {"px": DEFAULT_GAP_PX}
_COMBINED: np.ndarray | None | bool = None
_COMBINED_FOR_GAP: dict = {}
# Detector ids per alias (replaced from the setup by set_mask_config) and row flip.
_MASK_CONFIG = {"ids": {"PRIMARY": "H02-W0244", "SECONDARY": "H04-W0308"}, "flip_rows": True}
_CHIP_CACHE: dict = {}


def set_mask_config(config) -> dict:
    """Detector ids (detectors list) and bad_pixel_mask_flip_rows from the setup."""
    ids = dict(_MASK_CONFIG["ids"])
    flip = True
    if isinstance(config, dict):
        for det in config.get("detectors") or []:
            if isinstance(det, dict) and det.get("alias") and det.get("id"):
                ids[str(det["alias"]).strip().upper()] = str(det["id"]).strip()
        value = config.get("bad_pixel_mask_flip_rows", True)
        flip = value.strip().lower() not in {"0", "false", "off", "no"} if isinstance(value, str) else bool(value)
    _MASK_CONFIG["ids"] = ids
    _MASK_CONFIG["flip_rows"] = flip
    _CHIP_CACHE.clear()
    _COMBINED_FOR_GAP.clear()
    return {"ids": ids, "flip_rows": flip, "files": {a: str(_detector_mask_file(a)) for a in ids}}


def _detector_mask_file(alias: str):
    """The per-detector mask file for an alias, or None."""
    det_id = _MASK_CONFIG["ids"].get(str(alias).strip().upper())
    if not det_id:
        return None
    for name in (det_id.replace("-", "_"), det_id):
        path = MASK_DIR / ("%s.tiff" % name)
        if path.is_file():
            return path
    return None


def combine_gap_px() -> int:
    """Columns between PRIMARY and SECONDARY in the combined image (setup: detector_gap_px)."""
    return int(_GAP["px"])


def set_combine_gap(config) -> int:
    """Read detector_gap_px from the setup config (default 43)."""
    value = DEFAULT_GAP_PX
    if isinstance(config, dict) and config.get("detector_gap_px") is not None:
        try:
            value = int(round(float(config.get("detector_gap_px"))))
        except (TypeError, ValueError):
            value = DEFAULT_GAP_PX
    _GAP["px"] = max(0, min(value, 1000))
    return _GAP["px"]


def split_combined(image, gap=None):
    """PRIMARY and SECONDARY (or None) from a PRIMARY | gap | SECONDARY image."""
    image = np.asarray(image)
    gap = combine_gap_px() if gap is None else int(gap)
    primary = image[:, :CHIP_PX]
    start = CHIP_PX + gap
    secondary = image[:, start : start + CHIP_PX] if image.shape[1] >= start + CHIP_PX else None
    return primary, secondary


def mask_enabled(config) -> bool:
    """True unless the setup config turns the bad-pixel mask off."""
    if not isinstance(config, dict) or "bad_pixel_mask" not in config:
        return True
    value = config.get("bad_pixel_mask")
    if isinstance(value, str):
        return value.strip().lower() not in {"0", "false", "off", "no"}
    return bool(value)


def _file_mask() -> np.ndarray | None:
    """bad_pixel_mask.tiff as booleans, in the file's own 44-pixel layout."""
    global _COMBINED
    if _COMBINED is False:
        return None
    if isinstance(_COMBINED, np.ndarray):
        return _COMBINED

    path = Path(__file__).with_name("bad_pixel_mask.tiff")
    arr = _read_tiff(path)
    if arr is None or arr.ndim != 2:
        _COMBINED = False
        return None
    _COMBINED = np.asarray(arr) > 0
    return _COMBINED


def combined_bad_mask(config=None) -> np.ndarray | None:
    """Return a boolean mask for the combined detector image (current gap), or None."""
    if not mask_enabled(config):
        return None
    gap = combine_gap_px()
    if gap in _COMBINED_FOR_GAP:
        return _COMBINED_FOR_GAP[gap]
    primary = _file_chip("PRIMARY")
    secondary = _file_chip("SECONDARY")
    if primary is None and secondary is None:
        return None
    empty = np.zeros((CHIP_PX, CHIP_PX), dtype=bool)
    primary = empty if primary is None else primary  # a detector without a mask has no bad pixels
    secondary = empty if secondary is None else secondary
    mask = np.hstack([primary, np.zeros((CHIP_PX, gap), dtype=bool), secondary])
    _COMBINED_FOR_GAP[gap] = mask
    return mask


def _file_chip(name: str) -> np.ndarray | None:
    """256x256 mask for PRIMARY / SECONDARY: the per-detector file, else the old combined TIFF."""
    if name in _CHIP_CACHE:
        return _CHIP_CACHE[name]
    chip = None
    path = _detector_mask_file(name)
    if path is not None:
        arr = _read_tiff(path)
        if arr is not None and np.shape(arr) == (CHIP_PX, CHIP_PX):
            chip = np.asarray(arr) > 0
            if _MASK_CONFIG["flip_rows"]:
                chip = np.flipud(chip)  # Pixet's row order -> Diffra's frames
    if chip is None:
        combined = _file_mask()
        if combined is not None:
            primary, secondary = split_combined(combined, MASK_FILE_GAP_PX)
            old = primary if name == "PRIMARY" else secondary
            if old is not None and old.shape == (CHIP_PX, CHIP_PX):
                chip = np.asarray(old, dtype=bool)
    _CHIP_CACHE[name] = chip
    return chip


def chip_bad_mask(alias: str, config=None) -> np.ndarray | None:
    """Return the 256×256 bad-pixel mask for PRIMARY or SECONDARY."""
    if not mask_enabled(config):
        return None
    name = str(alias or "").strip().upper()
    if name in ("PRIMARY", "SECONDARY"):
        chip = _file_chip(name)
    else:
        return None
    if chip is None:
        return None
    if chip.shape != (CHIP_PX, CHIP_PX):
        return None
    return np.asarray(chip, dtype=bool)


def apply_display_nans(image: np.ndarray, mask: np.ndarray | None) -> np.ndarray:
    """Copy image and set bad pixels to NaN so the colormap can draw them black."""
    shown = np.array(image, dtype=float, copy=True)
    if mask is None:
        return shown
    bad = np.asarray(mask, dtype=bool)
    height = min(shown.shape[0], bad.shape[0])
    width = min(shown.shape[1], bad.shape[1])
    shown[:height, :width][bad[:height, :width]] = np.nan
    return shown


def zero_bad_pixels(image, mask: np.ndarray | None):
    """Return a float copy with bad pixels set to 0. None stays None."""
    if image is None or mask is None:
        return image
    out = np.array(image, dtype=np.float64, copy=True)
    bad = np.asarray(mask, dtype=bool)
    height = min(out.shape[0], bad.shape[0])
    width = min(out.shape[1], bad.shape[1])
    out[:height, :width][bad[:height, :width]] = 0.0
    return out


def _read_tiff(path: Path):
    if not path.is_file():
        return None
    try:
        from PIL import Image

        return np.squeeze(np.array(Image.open(path)))
    except Exception:
        try:
            import tifffile

            return np.squeeze(np.array(tifffile.imread(path)))
        except Exception:
            return None
