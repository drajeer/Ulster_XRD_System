"""Fit an AgBh PONI from the captured PRIMARY frame (2 cm / 20 mm or 17 cm).

Shared assumptions: Cu Kα, beam on the right edge, rings to the left.
Beam centre = brightest 10×30 window.

  2 cm:  seed 0.020 m, up to 4 peaks (rings 2–5), rays 20°–160°
  17 cm: seed 0.170 m, up to 2 peaks (rings 1–2), rays 45°–135°

pyFAI refines PRIMARY. SECONDARY keeps that distance and Poni1, and searches
Poni2 from the saved seed so its AgBh peaks line up with PRIMARY. Accept PONI
stores that Poni2 for this working distance (2 cm and 17 cm are separate).
"""

from __future__ import annotations

import logging
import tempfile
from dataclasses import dataclass, field, replace
from pathlib import Path

import numpy as np
from pyFAI.calibrant import get_calibrant
from pyFAI.detectors import detector_factory
from pyFAI.geometryRefinement import GeometryRefinement
from pyFAI.integrator.azimuthal import AzimuthalIntegrator
from scipy.optimize import leastsq
from scipy.signal import find_peaks

logger = logging.getLogger(__name__)

try:
    # numexpr (used by pyFAI for geometry) runs MKL VML; with several OpenMP
    # runtimes loaded, its thread pools crashed Diffra in mkl_vml_avx2. One thread.
    import numexpr

    numexpr.set_num_threads(1)
    if getattr(numexpr, "use_vml", False):
        numexpr.set_vml_num_threads(1)
except Exception:
    logger.debug("numexpr thread limit not applied", exc_info=True)

from difra.gui.main_window_ext.technical.pyfai_numpy_only import use_numpy_in_pyfai

use_numpy_in_pyfai()

_AI_CACHE = {}
_AI_CACHE_MAX = 8

KERNEL_WIDTH = 10
KERNEL_HEIGHT = 30
N_ANGLES = 10
ANGLE_LO = 20.0
ANGLE_HI = 160.0
# Defaults match the 20 mm profile (kept for older callers / tests).
N_PEAKS = 4
MIN_RADIUS_PX = 20.0
RING_ORDERS = (2, 3, 4, 5)
RING_INDICES = (1, 2, 3, 4)
CU_WAVELENGTH_M = 1.5420920203134363e-10
DETECTOR_NAME = "maxipix1x1"
DIST_SEED_M = 0.020
CHIP_PX = 256
PIXEL_M = 55e-6
# SECONDARY sits to the right of PRIMARY, with the same gap the stage view draws.
# SECONDARY PONI from PRIMARY (setup: agbh_secondary_poni_delta_m):
#   Poni1_s    = Poni1_p + Poni1
#   Poni2_s    = Poni2_p + Poni2
#   Distance_s = Distance_p + Distance
DEFAULT_DELTA_PONI1_M = -3.8e-05
DEFAULT_DELTA_PONI2_M = -0.01636
DEFAULT_DELTA_DIST_M = 0.0


@dataclass(frozen=True)
class AgbhFitProfile:
    """Distance-specific AgBh ring pick rules."""

    label: str
    distance_cm: float
    dist_seed_m: float
    n_peaks: int
    ring_orders: tuple  # physical AgBh ring numbers for ratio check (R ∝ order)
    ring_indices: tuple  # pyFAI calibrant ring index per peak (0-based)
    min_radius_px: float
    min_peaks_ok: int  # peaks a ray must have to pass the spacing check
    file_tag: str
    # Peak pick: prominence is this fraction of the ray's intensity range. At 17 cm
    # ring 1 is far brighter than 2–3, so a 5% cut (as at 2 cm) only keeps ring 1.
    prominence_frac: float = 0.05
    # Minimum spacing between accepted peaks (px). ~half the AgBh ring step at that distance.
    min_peak_separation_px: float = 0.0
    # Optional per-peak radius floors (sorted by radius). Empty → all use min_radius_px.
    min_radii_px: tuple = field(default_factory=tuple)
    n_angles: int = N_ANGLES
    angle_lo_deg: float = ANGLE_LO
    angle_hi_deg: float = ANGLE_HI


# AgBh d-spacings are harmonic (d, d/2, d/3, …), so radius ratios ≈ ring-order ratios.
PROFILE_20MM = AgbhFitProfile(
    label="20 mm",
    distance_cm=2.0,
    dist_seed_m=0.020,
    n_peaks=4,
    # Ring 1 (~10 px) sits inside the beam splash; first clear peak is ring 2 (~19 px).
    ring_orders=(2, 3, 4, 5),
    ring_indices=(1, 2, 3, 4),
    min_radius_px=15.0,
    min_peaks_ok=2,
    file_tag="AGBH_20mm",
    prominence_frac=0.05,
    min_peak_separation_px=0.0,
    n_angles=10,
    angle_lo_deg=20.0,
    angle_hi_deg=160.0,
)
PROFILE_17CM = AgbhFitProfile(
    label="17 cm",
    distance_cm=17.0,
    dist_seed_m=0.170,
    n_peaks=2,
    ring_orders=(1, 2),
    ring_indices=(0, 1),
    min_radius_px=70.0,
    min_peaks_ok=2,
    file_tag="AGBH_17cm",
    # Rings ~80 px apart; only use first two AgBh rings at 17 cm.
    prominence_frac=0.004,
    min_peak_separation_px=40.0,
    min_radii_px=(70.0, 145.0),
    n_angles=10,
    angle_lo_deg=45.0,
    angle_hi_deg=135.0,
)
_FIT_PROFILES = (PROFILE_20MM, PROFILE_17CM)


def fit_profile_for_distance(distance_cm, config=None):
    """Return the AgBh fit profile for this distance, with optional setup overrides.

    Setup (Edit Setup Config), under agbh_auto_poni.by_distance_cm.<2|17>:
      min_radius_px, min_radii_px, n_peaks, ring_orders, ring_indices,
      min_peaks_ok, prominence_frac, min_peak_separation_px,
      n_angles, angle_lo_deg, angle_hi_deg, dist_seed_m, file_tag, label
    """
    if distance_cm is None:
        return None
    try:
        value = float(distance_cm)
    except (TypeError, ValueError):
        return None
    best = None
    best_delta = None
    for profile in _FIT_PROFILES:
        delta = abs(value - profile.distance_cm)
        if delta <= 1.0 and (best_delta is None or delta < best_delta):
            best = profile
            best_delta = delta
    if best is None:
        return None
    return _apply_agbh_setup_overrides(best, config)


def _agbh_setup_block(config, distance_cm):
    block = config.get("agbh_auto_poni") if isinstance(config, dict) else None
    if not isinstance(block, dict):
        return {}
    by_dist = block.get("by_distance_cm")
    if not isinstance(by_dist, dict):
        return {}
    for key, value in by_dist.items():
        try:
            if abs(float(key) - float(distance_cm)) <= 1.0 and isinstance(value, dict):
                return value
        except (TypeError, ValueError):
            continue
    return {}


def _apply_agbh_setup_overrides(profile, config):
    """Merge setup agbh_auto_poni overrides onto a built-in profile."""
    raw = _agbh_setup_block(config, profile.distance_cm)
    if not raw:
        return profile
    updates = {}

    def _float(key):
        if key not in raw:
            return
        try:
            updates[key] = float(raw[key])
        except (TypeError, ValueError):
            pass

    def _int(key):
        if key not in raw:
            return
        try:
            updates[key] = int(raw[key])
        except (TypeError, ValueError):
            pass

    def _tuple_num(key, cast=float):
        if key not in raw:
            return
        value = raw[key]
        if value is None:
            updates[key] = ()
            return
        if not isinstance(value, (list, tuple)):
            return
        try:
            updates[key] = tuple(cast(v) for v in value)
        except (TypeError, ValueError):
            pass

    for key in (
        "min_radius_px",
        "prominence_frac",
        "min_peak_separation_px",
        "angle_lo_deg",
        "angle_hi_deg",
        "dist_seed_m",
    ):
        _float(key)
    for key in ("n_peaks", "min_peaks_ok", "n_angles"):
        _int(key)
    _tuple_num("min_radii_px", float)
    _tuple_num("ring_orders", int)
    _tuple_num("ring_indices", int)
    if "file_tag" in raw and raw["file_tag"]:
        updates["file_tag"] = str(raw["file_tag"])
    if "label" in raw and raw["label"]:
        updates["label"] = str(raw["label"])
    if not updates:
        return profile
    return replace(profile, **updates)


@dataclass
class RayResult:
    angle_deg: float
    xs: np.ndarray
    ys: np.ndarray
    radius: np.ndarray
    intensity: np.ndarray
    peak_r: np.ndarray
    peak_i: np.ndarray
    peak_x: np.ndarray
    peak_y: np.ndarray


def _beam_centre_max_kernel(image, width=KERNEL_WIDTH, height=KERNEL_HEIGHT):
    img = np.asarray(image, dtype=np.float64)
    ny, nx = img.shape
    if ny < height or nx < width:
        raise ValueError(f"Image {img.shape} is smaller than the {width}×{height} beam window")
    integ = np.pad(img, ((1, 0), (1, 0)), mode="constant").cumsum(0).cumsum(1)
    best_sum = -np.inf
    best_r0 = best_c0 = 0
    for r0 in range(0, ny - height + 1):
        r1 = r0 + height
        for c0 in range(0, nx - width + 1):
            c1 = c0 + width
            total = integ[r1, c1] - integ[r0, c1] - integ[r1, c0] + integ[r0, c0]
            if total > best_sum:
                best_sum = float(total)
                best_r0, best_c0 = r0, c0
    cy = best_r0 + (height - 1) / 2.0
    cx = best_c0 + (width - 1) / 2.0
    return cx, cy, (best_r0, best_c0, best_r0 + height, best_c0 + width)


def _angle_to_direction(angle_deg):
    """0° is up, 90° is left. The beam is on the right edge, so the rings are to the left."""
    theta = np.deg2rad(angle_deg)
    return float(-np.sin(theta)), float(-np.cos(theta))


def _ray_profile(image, cx, cy, angle_deg, step=0.5):
    img = np.asarray(image, dtype=np.float64)
    ny, nx = img.shape
    dx, dy = _angle_to_direction(angle_deg)
    exits = []
    if dx > 1e-12:
        exits.append((nx - 1 - cx) / dx)
    elif dx < -1e-12:
        exits.append((0.0 - cx) / dx)
    if dy > 1e-12:
        exits.append((ny - 1 - cy) / dy)
    elif dy < -1e-12:
        exits.append((0.0 - cy) / dy)
    positive = [t for t in exits if t > 0]
    max_t = min(positive) if positive else 0.0
    n = int(np.floor(max_t / step)) + 1
    radii = np.arange(n, dtype=float) * step
    xs = cx + radii * dx
    ys = cy + radii * dy
    x0 = np.clip(np.floor(xs).astype(int), 0, nx - 1)
    y0 = np.clip(np.floor(ys).astype(int), 0, ny - 1)
    x1 = np.clip(x0 + 1, 0, nx - 1)
    y1 = np.clip(y0 + 1, 0, ny - 1)
    wx = xs - x0
    wy = ys - y0
    intensity = (
        (1 - wx) * (1 - wy) * img[y0, x0]
        + wx * (1 - wy) * img[y0, x1]
        + (1 - wx) * wy * img[y1, x0]
        + wx * wy * img[y1, x1]
    )
    return xs, ys, radii, intensity


def _find_profile_peaks(
    radius,
    intensity,
    n_peaks=N_PEAKS,
    min_radius_px=MIN_RADIUS_PX,
    prominence_frac=0.05,
    min_peak_separation_px=0.0,
    min_radii_px=(),
):
    if radius.size < 8:
        return np.array([]), np.array([])
    floors = tuple(float(v) for v in (min_radii_px or ()))
    if not floors:
        floors = (float(min_radius_px),)
    while len(floors) < int(n_peaks):
        floors = floors + (floors[-1],)
    smooth = np.convolve(intensity, np.ones(5) / 5.0, mode="same")
    valid = radius >= floors[0]
    if not np.any(valid):
        return np.array([]), np.array([])
    span = float(np.ptp(smooth[valid]))
    dr = float(radius[1] - radius[0]) if radius.size > 1 else 1.0
    sep = float(min_peak_separation_px or 0.0)
    if sep > 0:
        distance = max(3, int(round(sep / max(dr, 1e-6))))
    else:
        distance = max(3, int(0.5 / max(dr, 1e-6)))
    # Try the profile prominence first; if outer rings are too faint vs ring 1 /
    # the beam, retry with a softer cut so we still get n_peaks when possible.
    fractions = [max(float(prominence_frac), 1e-6)]
    soft = fractions[0] / 5.0
    if soft < fractions[0]:
        fractions.append(soft)
    idx = np.asarray([], dtype=int)
    for frac in fractions:
        prominence = max(frac * span, 1.0)
        # Peaks are found on the whole profile and then kept beyond min_radius_px.
        # Blanking the inside first made the cut-off itself look like a peak when
        # the profile there was still falling off ring 1.
        found, _props = find_peaks(smooth, prominence=prominence, distance=distance)
        found = np.asarray(found)
        if found.size:
            found = found[radius[found] >= floors[0]]
        if found.size >= int(n_peaks) or (found.size > idx.size):
            idx = found
        if idx.size >= int(n_peaks):
            break
    if not idx.size:
        return np.array([]), np.array([])
    # Greedy: assign peaks in radius order with each ring's minimum radius.
    order = idx[np.argsort(radius[idx])]
    chosen = []
    used = set()
    for peak_i in range(int(n_peaks)):
        floor = floors[peak_i]
        for j in order:
            if int(j) in used:
                continue
            if float(radius[j]) >= floor:
                chosen.append(int(j))
                used.add(int(j))
                break
    if not chosen:
        return np.array([]), np.array([])
    chosen = np.asarray(chosen, dtype=int)
    return radius[chosen].astype(float), intensity[chosen].astype(float)


def _analyse_ray(image, cx, cy, angle_deg, profile=PROFILE_20MM):
    xs, ys, radius, intensity = _ray_profile(image, cx, cy, angle_deg)
    peak_r, peak_i = _find_profile_peaks(
        radius,
        intensity,
        n_peaks=profile.n_peaks,
        min_radius_px=profile.min_radius_px,
        prominence_frac=profile.prominence_frac,
        min_peak_separation_px=profile.min_peak_separation_px,
        min_radii_px=getattr(profile, "min_radii_px", ()),
    )
    if peak_r.size:
        dx, dy = _angle_to_direction(angle_deg)
        peak_x = cx + peak_r * dx
        peak_y = cy + peak_r * dy
    else:
        peak_x = np.array([])
        peak_y = np.array([])
    return RayResult(angle_deg, xs, ys, radius, intensity, peak_r, peak_i, peak_x, peak_y)


def _control_points_from_rays(rays, profile=PROFILE_20MM):
    rows = []
    ring_indices = profile.ring_indices
    for ray in rays:
        for peak_i, (px, py) in enumerate(zip(ray.peak_x, ray.peak_y)):
            if peak_i >= len(ring_indices):
                break
            rows.append((float(py), float(px), int(ring_indices[peak_i])))
    if not rows:
        raise RuntimeError("No AgBh ring peaks were found on the PRIMARY frame")
    return np.asarray(rows, dtype=float)


def _seed_geometry_from_beam(cx, cy, dist_m, wavelength):
    det = detector_factory(DETECTOR_NAME)
    ai = AzimuthalIntegrator(detector=det, wavelength=wavelength)
    ai.setFit2D(directDist=dist_m * 1e3, centerX=cx, centerY=cy, tilt=0.0, tiltPlanRotation=0.0)
    return float(ai.dist), float(ai.poni1), float(ai.poni2)


def _refine_poni(control_points, cx, cy, wavelength=CU_WAVELENGTH_M, dist_seed_m=DIST_SEED_M):
    cal = get_calibrant("AgBh")
    cal.wavelength = wavelength
    det = detector_factory(DETECTOR_NAME)
    dist0, poni1_0, poni2_0 = _seed_geometry_from_beam(cx, cy, dist_seed_m, wavelength)
    gr = GeometryRefinement(
        data=control_points,
        calibrant=cal,
        detector=det,
        wavelength=wavelength,
        dist=dist0,
        poni1=poni1_0,
        poni2=poni2_0,
        rot1=0.0,
        rot2=0.0,
        rot3=0.0,
    )
    # pyFAI refine2/refine3 abort on this Windows build. Same fit: free
    # distance and beam position, rotations and wavelength held fixed.
    def _residual(param, d1, d2, rings):
        full = np.array([param[0], param[1], param[2], 0.0, 0.0, 0.0], dtype=np.float64)
        return gr.residu1(full, d1, d2, rings)

    start = np.array([gr.dist, gr.poni1, gr.poni2], dtype=np.float64)
    fitted, _rc = leastsq(
        _residual,
        start,
        args=(control_points[:, 0], control_points[:, 1], control_points[:, 2]),
    )
    gr.set_param([float(fitted[0]), float(fitted[1]), float(fitted[2]), 0.0, 0.0, 0.0])
    with tempfile.NamedTemporaryFile("w", suffix=".poni", delete=False, encoding="utf-8") as handle:
        path = handle.name
    try:
        gr.write(path)
        poni_text = Path(path).read_text(encoding="utf-8")
    finally:
        Path(path).unlink(missing_ok=True)
    return gr, _ensure_detector_shape(poni_text)


def _parse_poni_float(poni, key):
    for raw in str(poni or "").splitlines():
        line = raw.strip()
        if not line.startswith(key):
            continue
        rest = line[len(key) :]
        if rest and rest[0] not in ": \t=":
            continue
        rest = rest.lstrip(" :\t=")
        try:
            return float(rest.split()[0])
        except (ValueError, IndexError):
            return None
    return None


def _set_poni_float(poni, key, value):
    new_line = f"{key}: {value}"
    out = []
    replaced = False
    for raw in str(poni or "").splitlines():
        line = raw.strip()
        if line.startswith(key):
            rest = line[len(key) :]
            if not rest or rest[0] in ": \t=":
                out.append(new_line)
                replaced = True
                continue
        out.append(raw)
    if not replaced:
        out.append(new_line)
    return "\n".join(out) + "\n"


def _ensure_detector_shape(poni):
    config = (
        'Detector_config: {"pixel1": 5.5e-05, "pixel2": 5.5e-05, '
        '"max_shape": [256, 256], "orientation": 3}'
    )
    out = []
    replaced = False
    for raw in str(poni or "").splitlines():
        if raw.strip().startswith("Detector_config:"):
            if not replaced:
                out.append(config)
                replaced = True
            continue
        out.append(raw)
    if not replaced:
        inserted = False
        rewritten = []
        for line in out:
            rewritten.append(line)
            if not inserted and line.strip().startswith("Detector:"):
                rewritten.append(config)
                inserted = True
        out = rewritten if inserted else [config, *out]
    text = "\n".join(out)
    return text if text.endswith("\n") else text + "\n"


def secondary_poni2(poni2_p, d_poni2):
    """Poni2_s = Poni2_p + d_poni2."""
    return float(poni2_p) + float(d_poni2)


def _secondary_from_primary(primary_poni, d_poni1, d_poni2, d_dist=0.0):
    out = primary_poni
    p1 = _parse_poni_float(primary_poni, "Poni1")
    p2 = _parse_poni_float(primary_poni, "Poni2")
    dist = _parse_poni_float(primary_poni, "Distance")
    if p1 is not None:
        out = _set_poni_float(out, "Poni1", p1 + d_poni1)
    if p2 is not None:
        out = _set_poni_float(out, "Poni2", secondary_poni2(p2, d_poni2))
    if dist is not None and d_dist:
        out = _set_poni_float(out, "Distance", dist + d_dist)
    return _ensure_detector_shape(out)


def _distance_key(distance_cm):
    """Setup key for a working distance. 2 cm and 17 cm keep their own offsets."""
    try:
        value = float(distance_cm)
    except (TypeError, ValueError):
        return None
    if abs(value - 2.0) <= 1.0:
        return "2"
    if abs(value - 17.0) <= 1.0:
        return "17"
    return "%g" % value


def secondary_delta_m(config, distance_cm=None):
    """(ΔPoni1, ΔPoni2, ΔDistance) from the setup, defaults if missing.

    A distance uses its own by_distance_cm entry when one has been accepted.
    Missing fields fall back to the top-level seed (the original single offset).
    """
    block = {}
    if isinstance(config, dict):
        raw = config.get("agbh_secondary_poni_delta_m")
        if isinstance(raw, dict):
            block = raw
    chosen = block
    if distance_cm is not None:
        by_distance = block.get("by_distance_cm") if isinstance(block, dict) else None
        key = _distance_key(distance_cm)
        entry = by_distance.get(key) if isinstance(by_distance, dict) and key else None
        if isinstance(entry, dict):
            chosen = dict(block)
            for name in ("Poni1", "Poni2", "Distance"):
                if name in entry:
                    chosen[name] = entry[name]

    def _value(key, default):
        try:
            return float(chosen.get(key, default))
        except (TypeError, ValueError):
            return default

    return (
        _value("Poni1", DEFAULT_DELTA_PONI1_M),
        _value("Poni2", DEFAULT_DELTA_PONI2_M),
        _value("Distance", DEFAULT_DELTA_DIST_M),
    )


def _curve_peaks(q, intensity):
    """q positions of the clear peaks on an I(q) curve."""
    qq = np.asarray(q, dtype=float).reshape(-1)
    yy = np.asarray(intensity, dtype=float).reshape(-1)
    count = min(qq.size, yy.size)
    qq, yy = qq[:count], yy[:count]
    # AgBh orders are about 1.07 nm^-1 apart. Stay on the clear rings, not the high-q tail.
    keep = np.isfinite(qq) & np.isfinite(yy) & (yy > 0) & (qq >= 0.8) & (qq <= 8.0)
    qq, yy = qq[keep], yy[keep]
    if qq.size < 8:
        return np.array([])
    logy = np.log10(yy)
    kernel = np.array([1.0, 2.0, 3.0, 2.0, 1.0])
    kernel /= kernel.sum()
    smooth = np.convolve(logy, kernel, mode="same")
    span = float(np.nanmax(smooth) - np.nanmedian(smooth))
    prominence = max(0.08, 0.12 * span)
    index, _props = find_peaks(smooth, prominence=prominence, distance=3)
    return qq[index]


def _peak_mismatch(primary_q, secondary_q):
    """Mean |Δq| when each PRIMARY peak takes its own nearest SECONDARY peak.

    A peak left over (one ring slipped onto the next) adds a penalty, so lining
    up the same rings scores better than a one-ring shift.
    """
    primary_q = np.sort(np.asarray(primary_q, dtype=float))
    secondary_q = np.sort(np.asarray(secondary_q, dtype=float))
    if primary_q.size < 2 or secondary_q.size < 2:
        return 1.0e6
    used = set()
    matched = []
    for q_value in primary_q:
        order = np.argsort(np.abs(secondary_q - q_value))
        for idx in order:
            index = int(idx)
            if index in used:
                continue
            nearest = abs(float(secondary_q[index]) - float(q_value))
            # Half an AgBh order. A one-ring slip cannot claim the same peak.
            if nearest <= 0.45:
                used.add(index)
                matched.append(nearest)
            break
    if len(matched) < 2:
        return 1.0e6
    missing = int(primary_q.size - len(matched))
    return float(np.mean(matched) + 0.5 * missing)


def _secondary_peak_score(primary_peaks, secondary_image, primary_poni, d1, d2, d_dist, config):
    from difra.gui.main_window_ext.technical.bad_pixel_mask import chip_bad_mask

    poni = _secondary_from_primary(primary_poni, d1, d2, d_dist)
    q_s, intensity_s, _note = _integrate_iq(
        _ai_from_poni(poni), secondary_image, mask=chip_bad_mask("SECONDARY", config)
    )
    if not _usable_iq(q_s, intensity_s):
        return 1.0e6
    return _peak_mismatch(primary_peaks, _curve_peaks(q_s, intensity_s))


def _search_secondary_poni2(primary_peaks, secondary_image, primary_poni, d1, d2, d_dist, config):
    """Poni2 offset, in metres, that lines SECONDARY AgBh peaks up with PRIMARY.

    The search starts at the current seed and keeps that seed if no trial matches.
    """
    seed = float(d2)
    if primary_peaks.size < 2 or secondary_image is None:
        return seed, None

    def best_in(center, span, step):
        found = float(center)
        found_score = 1.0e6
        trials = np.arange(center - span, center + span + step * 0.5, step)
        for trial in trials:
            score = _secondary_peak_score(
                primary_peaks, secondary_image, primary_poni, d1, float(trial), d_dist, config
            )
            closer = abs(float(trial) - seed) < abs(found - seed) - 1.0e-9
            if score < found_score - 1.0e-6 or (abs(score - found_score) <= 1.0e-6 and closer):
                found, found_score = float(trial), score
        return found, found_score

    # Coarse ±0.2 mm (0.025 mm steps); fine ±0.02 mm (0.0025 mm steps).
    center = seed
    coarse_score = 1.0e6
    for _pass in range(3):
        coarse, coarse_score = best_in(center, 0.0002, 0.000025)
        if coarse_score >= 1.0e6 or abs(abs(coarse - center) - 0.0002) > 0.00002:
            break
        center = coarse
    refined, refined_score = best_in(coarse, 0.00002, 0.0000025)
    if refined_score >= 1.0e6:
        logger.info("SECONDARY Poni2 search found no peak match; keeping seed %.6g m", seed)
        return seed, None
    logger.info(
        "SECONDARY Poni2 %.6g m (seed %.6g m), peak mismatch %.4g nm^-1",
        refined, seed, refined_score,
    )
    return refined, refined_score


def _remember_secondary_delta(owner, distance_cm, d1, d2, d_dist):
    """Store this distance's SECONDARY offset. Called only after Accept PONI."""
    import json
    import os
    from pathlib import Path

    config = getattr(owner, "config", None)
    if not isinstance(config, dict):
        return
    block = config.get("agbh_secondary_poni_delta_m")
    if not isinstance(block, dict):
        block = {}
    else:
        block = dict(block)
    key = _distance_key(distance_cm)
    if key is None:
        return
    by_distance = block.get("by_distance_cm")
    if not isinstance(by_distance, dict):
        by_distance = {}
    else:
        by_distance = dict(by_distance)
    by_distance[key] = {
        "Poni1": float(d1),
        "Poni2": float(d2),
        "Distance": float(d_dist),
    }
    block["by_distance_cm"] = by_distance
    config["agbh_secondary_poni_delta_m"] = block

    def _patch(path):
        path = Path(path)
        if not path.is_file():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            logger.warning("Could not read %s to store the SECONDARY offset", path, exc_info=True)
            return
        if not isinstance(data, dict):
            return
        current = data.get("agbh_secondary_poni_delta_m")
        if not isinstance(current, dict):
            current = {}
        current = dict(current)
        saved = current.get("by_distance_cm")
        if not isinstance(saved, dict):
            saved = {}
        else:
            saved = dict(saved)
        saved[key] = dict(by_distance[key])
        current["by_distance_cm"] = saved
        data["agbh_secondary_poni_delta_m"] = current
        path.write_text(json.dumps(data, indent=4) + "\n", encoding="utf-8")

    active = getattr(owner, "_active_config_path", None)
    if active:
        active = Path(active)
        _patch(active)
        name = active.name
        for folder in (
            Path(r"C:\ProgramData\Diffra\Ulster_Copper_2\local_overrides\config\setups"),
            Path(r"C:\ProgramData\Diffra\Ulster_Copper_2\app\src\difra\resources\config\setups"),
        ):
            other = folder / name
            try:
                same = other.is_file() and active.is_file() and os.path.samefile(other, active)
            except OSError:
                same = False
            if not same:
                _patch(other)
        remembered = Path(os.environ.get("LOCALAPPDATA", "")) / "Diffra" / "technical_measurement_seconds.json"
        if remembered.is_file():
            try:
                saved = json.loads(remembered.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                saved = None
            entry = saved.get(name) if isinstance(saved, dict) else None
            if isinstance(entry, dict):
                entry["agbh_secondary_poni_delta_m"] = dict(block)
                remembered.write_text(json.dumps(saved, indent=2) + "\n", encoding="utf-8")
    if hasattr(owner, "_log_technical_event"):
        owner._log_technical_event(
            "SECONDARY offset at %s cm accepted: dPoni2=%.6g m (dPoni1=%.6g m, dDistance=%.6g m)"
            % (key, d2, d1, d_dist)
        )


def accepted_ponis_path():
    """Last Accept PONI for 2 cm and 17 cm. Not part of the setup, so a restart keeps it."""
    import os
    from pathlib import Path

    return Path(os.environ.get("LOCALAPPDATA", "")) / "Diffra" / "accepted_ponis.json"


def read_accepted_ponis():
    """{"2": {"PRIMARY": text, "SECONDARY": text}, "17": ...}."""
    import json

    path = accepted_ponis_path()
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        logger.warning("Could not read %s", path, exc_info=True)
        return {}
    if not isinstance(raw, dict):
        return {}
    loaded = {}
    for key, block in raw.items():
        distance_key = _distance_key(key)
        if distance_key is None or not isinstance(block, dict):
            continue
        texts = {}
        for alias in ("PRIMARY", "SECONDARY"):
            text = block.get(alias)
            if isinstance(text, str) and text.strip():
                texts[alias] = text
        if texts:
            loaded[distance_key] = texts
    return loaded


def accepted_ponis_for(distance_cm):
    key = _distance_key(distance_cm)
    if key is None:
        return None
    return read_accepted_ponis().get(key)


def _cache_accepted_ponis(owner, distance_cm, texts):
    """Keep PRIMARY/SECONDARY text as last-used for this distance.

    Does not point poni_files at accepted_ponis.json (that is not a .poni file).
    Existing real .poni paths are left alone; otherwise path stays empty and the
    in-memory owner.ponis text is used.
    """
    key = _distance_key(distance_cm)
    if key is None or not texts:
        return
    if not isinstance(getattr(owner, "ponis_by_distance", None), dict):
        owner.ponis_by_distance = {}
    owner.ponis_by_distance[float(key)] = dict(texts)
    if not isinstance(getattr(owner, "ponis", None), dict):
        owner.ponis = {}
    owner.ponis.update(texts)
    if not isinstance(getattr(owner, "poni_files", None), dict):
        owner.poni_files = {}
    for alias, text in texts.items():
        if not (isinstance(text, str) and text.strip()):
            continue
        info = owner.poni_files.get(alias)
        if not isinstance(info, dict):
            info = {}
        path = str(info.get("path") or "").strip()
        if path.lower().endswith(".json") or path == str(accepted_ponis_path()):
            path = ""
        owner.poni_files[alias] = {
            "path": path,
            "name": str(info.get("name") or ("%scm_%s.poni" % (key, alias))),
        }


def remember_accepted_ponis(owner, distance_cm, primary_poni, secondary_poni):
    """Write the PONIs the operator just accepted. Reject does not call this."""
    import json

    key = _distance_key(distance_cm)
    if key is None:
        return
    texts = {}
    if isinstance(primary_poni, str) and primary_poni.strip():
        texts["PRIMARY"] = primary_poni
    if isinstance(secondary_poni, str) and secondary_poni.strip():
        texts["SECONDARY"] = secondary_poni
    if not texts:
        return
    path = accepted_ponis_path()
    data = {}
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                data = raw
        except (OSError, json.JSONDecodeError):
            data = {}
    data[key] = texts
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    _cache_accepted_ponis(owner, key, texts)
    if hasattr(owner, "_log_technical_event"):
        owner._log_technical_event(
            "Accepted PONI saved for %s cm (%s)" % (key, ", ".join(sorted(texts)))
        )


def _saved_poni_files(config):
    """Newest AGBH_20mm / AGBH_17cm PRIMARY and SECONDARY files on disk."""
    from difra.gui.main_window_ext.technical.helpers import (
        _get_technical_archive_folder,
        _get_technical_storage_folder,
    )

    storage = Path(_get_technical_storage_folder(config))
    folders = [storage, storage.parent / "technical_dual_hold", Path(_get_technical_archive_folder(config))]
    tags = {"2": "AGBH_20mm", "17": "AGBH_17cm"}
    found = {}
    for key, tag in tags.items():
        texts = {}
        for alias in ("PRIMARY", "SECONDARY"):
            name = "%s_%s.poni" % (tag, alias)
            newest = None
            for folder in folders:
                if not folder.is_dir():
                    continue
                for path in folder.rglob(name):
                    try:
                        mtime = path.stat().st_mtime
                    except OSError:
                        continue
                    if newest is None or mtime >= newest[0]:
                        newest = (mtime, path)
            if newest is not None:
                try:
                    text = newest[1].read_text(encoding="utf-8")
                except OSError:
                    text = ""
                if text.strip():
                    texts[alias] = text
        if texts:
            found[key] = texts
    return found


def install_accepted_ponis(owner):
    """Put the last saved 2 cm and 17 cm PONIs on the window. Returns True if any were loaded."""
    loaded = read_accepted_ponis()
    try:
        saved = _saved_poni_files(getattr(owner, "config", None))
    except Exception:
        logger.warning("Could not search saved PONI files", exc_info=True)
        saved = {}
    for key, texts in saved.items():
        have = loaded.get(key) if isinstance(loaded.get(key), dict) else {}
        if "PRIMARY" not in have or "SECONDARY" not in have:
            merged = dict(have)
            merged.update(texts)
            loaded[key] = merged
    if not loaded:
        return False
    if not isinstance(getattr(owner, "ponis_by_distance", None), dict):
        owner.ponis_by_distance = {}
    for key, texts in loaded.items():
        owner.ponis_by_distance[float(key)] = dict(texts)
    apply = getattr(owner, "_apply_ponis_for_working_distance", None)
    applied = False
    if callable(apply):
        try:
            applied = bool(apply())
        except Exception:
            logger.warning("Could not apply the last accepted PONIs", exc_info=True)
    if not applied:
        from difra.gui.main_window_ext.technical.distance_settings import nearest_distance

        try:
            current = nearest_distance(getattr(owner, "working_distance_cm", None))
        except Exception:
            current = 2.0
        texts = loaded.get(_distance_key(current))
        if texts:
            _cache_accepted_ponis(owner, current, texts)
            applied = True
    view = getattr(owner, "detector_view", None)
    if applied and view is not None and hasattr(view, "refresh_iq"):
        try:
            view.refresh_iq()
        except Exception:
            logger.debug("I(q) was not redrawn after loading PONIs", exc_info=True)
    if applied and hasattr(owner, "_log_technical_event"):
        owner._log_technical_event(
            "Startup: using last saved PONIs for %s cm" % ", ".join(sorted(loaded))
        )
    logger.info("Last saved PONIs loaded for %s cm", ", ".join(sorted(loaded)))
    return applied


def _agbh_q_nm():
    cal = get_calibrant("AgBh")
    d_a = np.asarray(cal.dspacing, dtype=float)
    return 2.0 * np.pi / (d_a * 0.1)


# Combined I(q): q limits per working distance (setup: iq_combine.by_distance_cm).
# A missing limit means none: at 17 cm everything is combined.
DEFAULT_COMBINE_LIMITS = {
    2.0: {"secondary_min_q_nm": 5.0, "primary_max_q_nm": 20.0},
    17.0: {},
}
COMBINED_LABEL = "PRIMARY + SECONDARY (mean in overlap)"


def combine_settings(config, distance_cm=None):
    """(SECONDARY q minimum, PRIMARY q maximum) in nm^-1 for this distance; None = no limit."""
    table = dict((float(k), v) for k, v in DEFAULT_COMBINE_LIMITS.items())
    block = config.get("iq_combine") if isinstance(config, dict) else None
    by_distance = block.get("by_distance_cm") if isinstance(block, dict) else None
    if isinstance(by_distance, dict):
        for key, value in by_distance.items():
            try:
                table[float(key)] = value if isinstance(value, dict) else {}
            except (TypeError, ValueError):
                continue
    if distance_cm is None or not table:
        return None, None
    try:
        nearest = min(table, key=lambda d: abs(d - float(distance_cm)))
    except (TypeError, ValueError):
        return None, None
    if abs(nearest - float(distance_cm)) > 1.0:
        return None, None
    limits = table[nearest]

    def _q(key):
        try:
            value = limits.get(key)
            return None if value is None else float(value)
        except (TypeError, ValueError):
            return None

    return _q("secondary_min_q_nm"), _q("primary_max_q_nm")


def combine_iq(q_p, i_p, q_s, i_s, secondary_min_q=None, primary_max_q=None, positive_only=True):
    """One I(q) from PRIMARY and SECONDARY.

    SECONDARY below `secondary_min_q` and PRIMARY above `primary_max_q` (nm^-1) are
    left out (None = no limit). Where both detectors cover q, the result is the mean
    of PRIMARY and SECONDARY (SECONDARY linearly interpolated onto the PRIMARY q
    bins); elsewhere each detector's own points. Empty or non-positive bins are left
    out. Returns (q, intensity), sorted by q.
    """

    def _clean(q_values, i_values, q_min=None, q_max=None):
        qq = np.asarray(q_values if q_values is not None else [], dtype=float).reshape(-1)
        yy = np.asarray(i_values if i_values is not None else [], dtype=float).reshape(-1)
        count = min(qq.size, yy.size)
        qq, yy = qq[:count], yy[:count]
        keep = np.isfinite(qq) & np.isfinite(yy)
        if positive_only:  # log plots; a linear plot keeps zero/negative (BG-corrected) bins
            keep &= yy > 0
        if q_min is not None:
            keep &= qq >= float(q_min)
        if q_max is not None:
            keep &= qq <= float(q_max)
        order = np.argsort(qq[keep])
        return qq[keep][order], yy[keep][order]

    qp, ip = _clean(q_p, i_p, q_max=primary_max_q)
    qs, is_ = _clean(q_s, i_s, q_min=secondary_min_q)
    if qs.size == 0:
        return qp, ip
    if qp.size == 0:
        return qs, is_
    lo = max(qp[0], qs[0])
    hi = min(qp[-1], qs[-1])
    if lo >= hi:  # no shared q range: keep both as they are
        q_all = np.concatenate([qp, qs])
        order = np.argsort(q_all)
        return q_all[order], np.concatenate([ip, is_])[order]
    in_p = (qp >= lo) & (qp <= hi)
    mean = 0.5 * (ip[in_p] + np.interp(qp[in_p], qs, is_))
    outside_s = (qs < lo) | (qs > hi)
    q_all = np.concatenate([qp[~in_p], qp[in_p], qs[outside_s]])
    i_all = np.concatenate([ip[~in_p], mean, is_[outside_s]])
    order = np.argsort(q_all)
    return q_all[order], i_all[order]


def smooth_combine_iq(q, intensity, boundaries):
    """Remove the step at each combine cut.

    At a cut q0, the next bin is some y above the last bin at or below q0.
    Subtract y from every intensity after q0 so that bin meets the one before it.
    Lower cuts are applied first, so each join matches the segment already corrected
    before it. A cut of None, or a cut with no bin on one side, is skipped.
    """
    qq = np.asarray(q if q is not None else [], dtype=float).reshape(-1)
    yy = np.asarray(intensity if intensity is not None else [], dtype=float).reshape(-1)
    count = min(qq.size, yy.size)
    qq, yy = qq[:count].copy(), yy[:count].copy()
    if qq.size < 2:
        return qq, yy
    order = np.argsort(qq)
    qq, yy = qq[order], yy[order]
    cuts = []
    for value in boundaries or ():
        if value is None:
            continue
        try:
            cuts.append(float(value))
        except (TypeError, ValueError):
            continue
    for q0 in sorted(cuts):
        before = np.flatnonzero(qq <= q0)
        after = np.flatnonzero(qq > q0)
        if before.size == 0 or after.size == 0:
            continue
        left = yy[int(before[-1])]
        right = yy[int(after[0])]
        if not (np.isfinite(left) and np.isfinite(right)):
            continue
        yy[int(after[0]) :] = yy[int(after[0]) :] - (right - left)
    return qq, yy


SAXS_WAXS_JOIN_Q_NM = 3.0  # SAXS (17 cm) through this q; WAXS (2 cm) after it


def _intensity_at_q(q, intensity, q0):
    """Intensity at q0: the bin on q0, otherwise a linear interpolation across it."""
    qq = np.asarray(q if q is not None else [], dtype=float).reshape(-1)
    yy = np.asarray(intensity if intensity is not None else [], dtype=float).reshape(-1)
    count = min(qq.size, yy.size)
    qq, yy = qq[:count], yy[:count]
    good = np.isfinite(qq) & np.isfinite(yy)
    qq, yy = qq[good], yy[good]
    if qq.size == 0:
        return None
    order = np.argsort(qq)
    qq, yy = qq[order], yy[order]
    exact = np.flatnonzero(np.abs(qq - float(q0)) <= 1e-9 * max(1.0, abs(float(q0))))
    if exact.size:
        return float(np.mean(yy[exact]))
    below = np.flatnonzero(qq < float(q0))
    above = np.flatnonzero(qq > float(q0))
    if below.size and above.size:
        i, j = int(below[-1]), int(above[0])
        span = float(qq[j] - qq[i])
        if span == 0.0:
            return float(yy[i])
        return float(yy[i] + (yy[j] - yy[i]) * ((float(q0) - qq[i]) / span))
    nearest = int(np.argmin(np.abs(qq - float(q0))))
    if abs(float(qq[nearest]) - float(q0)) <= 1.0:
        return float(yy[nearest])
    return None


def _median_bin_width(q_values):
    """Typical spacing of an I(q) curve, nm^-1."""
    qq = np.asarray(q_values, dtype=float).reshape(-1)
    if qq.size < 2:
        return None
    step = np.diff(qq)
    step = step[np.isfinite(step) & (step > 0)]
    if step.size == 0:
        return None
    return float(np.median(step))


def _rebin_iq(q_values, intensity, width):
    """Average I(q) into bins of `width` nm^-1. Edges sit on multiples of that width.

    A curve that is already this wide, or wider, is returned unchanged.
    """
    qq = np.asarray(q_values, dtype=float).reshape(-1)
    yy = np.asarray(intensity, dtype=float).reshape(-1)
    width = float(width)
    if qq.size == 0 or not (width > 0):
        return qq, yy
    current = _median_bin_width(qq)
    if current is not None and current >= width * 0.99:
        return qq, yy
    npt, (low, high) = _q_edges(float(qq.min()), float(qq.max()), width)
    edges = np.linspace(low, high, int(npt) + 1)
    bins = np.digitize(qq, edges[1:-1])
    sums = np.bincount(bins, weights=yy, minlength=int(npt))
    counts = np.bincount(bins, minlength=int(npt))
    rebinned = np.full(int(npt), np.nan, dtype=float)
    filled = counts > 0
    rebinned[filled] = sums[filled] / counts[filled]
    centres = 0.5 * (edges[:-1] + edges[1:])
    keep = np.isfinite(rebinned)
    return centres[keep], rebinned[keep]


def merge_saxs_waxs_iq(q_saxs, i_saxs, q_waxs, i_waxs, q_join=SAXS_WAXS_JOIN_Q_NM):
    """One I(q): SAXS at and below q_join, WAXS above it.

    SAXS is averaged onto the WAXS bin width first, so the joined curve has one
    spacing. WAXS is then multiplied by one factor so its value at q_join equals
    the SAXS value there. Returns (q, intensity, scale). scale is 1 when the
    join value cannot be read.
    """
    def _clean(q_values, i_values):
        qq = np.asarray(q_values if q_values is not None else [], dtype=float).reshape(-1)
        yy = np.asarray(i_values if i_values is not None else [], dtype=float).reshape(-1)
        count = min(qq.size, yy.size)
        qq, yy = qq[:count], yy[:count]
        good = np.isfinite(qq) & np.isfinite(yy)
        order = np.argsort(qq[good])
        return qq[good][order], yy[good][order]

    qs, iss = _clean(q_saxs, i_saxs)
    qw, iw = _clean(q_waxs, i_waxs)
    waxs_width = _median_bin_width(qw)
    if waxs_width:
        qs, iss = _rebin_iq(qs, iss, waxs_width)
    q0 = float(q_join)
    saxs_at = _intensity_at_q(qs, iss, q0)
    waxs_at = _intensity_at_q(qw, iw, q0)
    scale = 1.0
    if saxs_at is not None and waxs_at is not None and np.isfinite(waxs_at) and abs(waxs_at) > 0.0:
        scale = float(saxs_at) / float(waxs_at)
    if qw.size:
        iw = iw * scale
    q_out = np.concatenate([qs[qs <= q0], qw[qw > q0]]) if qs.size or qw.size else np.array([])
    i_out = np.concatenate([iss[qs <= q0], iw[qw > q0]]) if qs.size or qw.size else np.array([])
    if q_out.size == 0:
        return q_out, i_out, scale
    order = np.argsort(q_out)
    return q_out[order], i_out[order], scale


DEFAULT_IQ_Q_MIN_NM = 0.25  # I(q) plots start here unless another q min is set


def iq_q_limits(q_values, q_min=DEFAULT_IQ_Q_MIN_NM, q_max=None):
    """x range for an I(q) plot: q_min (None = data min) .. q_max (None = data max)."""
    q_values = np.asarray(q_values, dtype=float)
    q_values = q_values[np.isfinite(q_values)]
    data_lo = float(q_values.min()) if q_values.size else 0.5
    data_hi = float(q_values.max()) if q_values.size else 12.0
    lo = data_lo if q_min is None else float(q_min)
    hi = data_hi if q_max is None else float(q_max)
    if hi <= lo:
        lo, hi = data_lo, data_hi
    if hi <= lo:
        hi = lo + 1.0
    return lo, hi


def draw_iq_axes(ax, q, intensity, q_s, intensity_s, iq_error, iq_error_s, primary_poni, combine=False,
                 config=None, distance_cm=None, log_y=True, q_min=DEFAULT_IQ_Q_MIN_NM, q_max=None,
                 fitted_ring_indices=None):
    """PRIMARY and SECONDARY I(q), matching the AgBh technical result.

    combine=True draws one curve (combine_iq, q limits for distance_cm from the setup)
    instead of the two detectors. log_y=False: linear y axis, zero/negative points shown.
    q_min / q_max: x range (default 0.25 nm^-1 to the largest q); the y axis fits that range.
    """

    def _curve(q_values, intensity_values):
        qq = np.asarray(q_values, dtype=float).reshape(-1)
        yy = np.asarray(intensity_values, dtype=float).reshape(-1)
        count = min(qq.size, yy.size)
        qq, yy = qq[:count], yy[:count]
        good = np.isfinite(yy) & (yy > 0) if log_y else np.isfinite(yy)
        yy = np.where(good, yy, np.nan)
        return qq, yy

    ax.clear()
    if combine and q_s is not None and intensity_s is not None:
        min_s, max_p = combine_settings(config, distance_cm)
        plotted = [combine_iq(q, intensity, q_s, intensity_s, min_s, max_p, positive_only=bool(log_y))]
        ax.plot(plotted[0][0], plotted[0][1], color="C2", lw=1.8, zorder=3, label=COMBINED_LABEL)
    else:
        plotted = [_curve(q, intensity)]
        ax.plot(plotted[0][0], plotted[0][1], color="C0", lw=1.8, zorder=3, label="PRIMARY")
        if q_s is not None and intensity_s is not None:
            plotted.append(_curve(q_s, intensity_s))
            ax.plot(plotted[-1][0], plotted[-1][1], color="C1", lw=1.8, zorder=3, label="SECONDARY")
    kept_q = []
    kept_i = []
    for qq, yy in plotted:
        keep = np.isfinite(qq) & np.isfinite(yy)
        if np.any(keep):
            kept_q.append(qq[keep])
            kept_i.append(yy[keep])
    positive = np.concatenate(kept_i) if kept_i else np.array([])
    q_span = np.concatenate(kept_q) if kept_q else np.array([])
    # q range shown: q_min (default 0.25 nm^-1) .. q_max (None = the largest q).
    x_lo, x_hi = iq_q_limits(q_span, q_min, q_max)
    if positive.size:
        in_range = (q_span >= x_lo) & (q_span <= x_hi)
        if np.any(in_range):
            positive = positive[in_range]  # y axis fits what is visible
    y_top = float(np.nanmax(positive)) if positive.size else 1.0
    highlight = set(fitted_ring_indices if fitted_ring_indices is not None else RING_INDICES)
    for index, qi in enumerate(_agbh_q_nm()):
        if not (0.5 <= float(qi) <= 12.0):
            continue
        fitted = index in highlight
        ax.axvline(qi, color="C3" if fitted else "0.5", ls="--" if fitted else ":", lw=1.0, alpha=0.8)
        if positive.size:
            ax.text(
                qi,
                y_top,
                f" {index + 1}",
                rotation=90,
                va="top",
                ha="left",
                fontsize=7,
                color="C3" if fitted else "0.35",
            )
    ax.set_xlim(x_lo, x_hi)
    ax.set_xlabel(r"$q$ (nm$^{-1}$)")
    ax.set_ylabel("I(q)")
    ax.grid(True, alpha=0.3)
    ax.legend(fontsize=8)
    distance_mm = _parse_poni_float(primary_poni, "Distance")
    distance_mm = 0.0 if distance_mm is None else distance_mm * 1e3
    if positive.size:
        low = float(np.min(positive))
        high = float(np.max(positive))
        if log_y:
            if high <= low:
                high = low * 10.0
            ax.set_yscale("log")
            ax.set_ylim(low / 1.5, high * 1.5)
        else:
            ax.set_yscale("linear")
            span = (high - low) or abs(high) or 1.0
            ax.set_ylim(min(low, 0.0) - 0.03 * span, high + 0.05 * span)
        ax.set_title(f"I(q)    distance {distance_mm:.2f} mm")
    else:
        detail = "; ".join(part for part in (iq_error, iq_error_s) if part)
        ax.set_title(f"I(q) has no counts    {detail}"[:180])


def _ai_from_poni(poni):
    """Integrator for this PONI text, built once and reused (geometry is cached inside it)."""
    key = str(poni)
    ai = _AI_CACHE.get(key)
    if ai is None:
        if len(_AI_CACHE) >= _AI_CACHE_MAX:
            _AI_CACHE.clear()
        ai = _AI_CACHE[key] = _new_ai_from_poni(key)
    return ai


def _new_ai_from_poni(poni):
    with tempfile.NamedTemporaryFile("w", suffix=".poni", delete=False, encoding="utf-8") as handle:
        handle.write(poni)
        path = handle.name
    try:
        ai = AzimuthalIntegrator()
        ai.load(path)
    finally:
        Path(path).unlink(missing_ok=True)
    return ai


def _hot_cmap():
    import matplotlib

    try:
        cmap = matplotlib.colormaps["hot"]
    except Exception:
        cmap = matplotlib.cm.get_cmap("hot")
    if hasattr(cmap, "copy"):
        cmap = cmap.copy()
    cmap.set_bad("black")
    return cmap


def combine_gap():
    from difra.gui.main_window_ext.technical.bad_pixel_mask import combine_gap_px

    return combine_gap_px()


def combine_detector_images(secondary, primary, gap=None):
    """PRIMARY (H02) on the left, SECONDARY (H04) on the right, gap from the setup."""
    if gap is None:
        gap = combine_gap()
    left = np.asarray(primary if primary is not None else np.zeros((CHIP_PX, CHIP_PX)), dtype=np.float64)
    right = np.asarray(secondary if secondary is not None else np.zeros((CHIP_PX, CHIP_PX)), dtype=np.float64)
    height = max(left.shape[0], right.shape[0])

    def pad(image):
        if image.shape[0] >= height:
            return image
        return np.pad(image, ((0, height - image.shape[0]), (0, 0)), mode="constant")

    left = pad(left)
    right = pad(right)
    spacer = np.zeros((height, int(gap)), dtype=np.float64)
    return np.hstack([left, spacer, right])


def _container_distance_cm(owner):
    getter = getattr(owner, "_active_technical_container_path_obj", None)
    path = getter() if callable(getter) else None
    reader = getattr(owner, "_read_technical_container_distance_cm", None)
    if path is None or not callable(reader):
        return None
    try:
        value = reader(Path(path))
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def _working_distance_cm(owner):
    """2 cm / 17 cm from the toolbar toggle (falls back to nearest_distance)."""
    from difra.gui.main_window_ext.technical.distance_settings import nearest_distance

    raw = getattr(owner, "working_distance_cm", None)
    if raw is None:
        return None
    try:
        return float(nearest_distance(raw))
    except (TypeError, ValueError):
        return None


def _is_20mm(distance_cm):
    """True when the container is the 20 mm / 2 cm AgBh auto-PONI distance."""
    profile = fit_profile_for_distance(distance_cm)
    return profile is not None and abs(profile.distance_cm - 2.0) < 0.01


def _load_agbh_images(owner):
    from difra.gui.technical.pyfai_calibration_io import load_calibration_array

    collect = getattr(owner, "_collect_auto_poni_agbh_sources", None)
    if not callable(collect):
        raise RuntimeError("AgBh frames are not available on this window")
    sources = collect() or {}
    by_alias = {str(key).strip().upper(): value for key, value in sources.items()}
    if "PRIMARY" not in by_alias:
        raise RuntimeError("The PRIMARY AgBh frame was not stored")
    primary = np.asarray(load_calibration_array(by_alias["PRIMARY"]), dtype=np.float64)
    secondary = None
    if "SECONDARY" in by_alias:
        secondary = np.asarray(load_calibration_array(by_alias["SECONDARY"]), dtype=np.float64)
    return primary, secondary


FIT_ROUNDS = 4             # refit from the fitted centre until it settles
FIT_CENTRE_TOL_PX = 0.5
RING_RATIO_TOL = 0.12      # peak spacing vs ring-order ratios (2 cm: 1:1.5:2; 17 cm: 1:2:3)


def _ray_labels_ok(ray, profile=PROFILE_20MM):
    """True when the ray's first peaks are spaced like profile.ring_orders.

    A ray drawn from a centre that is off the true one can miss the inner ring;
    its first peak is then a higher order and the spacing no longer matches.
    """
    radii = np.asarray(ray.peak_r, dtype=float)
    orders = profile.ring_orders
    need = max(2, int(profile.min_peaks_ok))
    if radii.size < need or radii[0] <= 0:
        return False
    for i in range(1, min(radii.size, len(orders))):
        expected = float(orders[i]) / float(orders[0])
        if abs(radii[i] / radii[0] - expected) > RING_RATIO_TOL:
            return False
    return True


def _distance_bounds_m(profile):
    """Allowed refined sample–detector distance for this profile (metres)."""
    seed = float(profile.dist_seed_m)
    if abs(float(profile.distance_cm) - 2.0) < 0.5:
        return 0.010, 0.040  # 10–40 mm around the 20 mm seed
    if abs(float(profile.distance_cm) - 17.0) < 1.0:
        return 0.120, 0.220  # 12–22 cm around the 17 cm seed
    return 0.5 * seed, 2.0 * seed


def _clamp_centre(cx, cy, shape):
    """Keep the beam centre on the PRIMARY chip during fit rounds."""
    ny, nx = int(shape[0]), int(shape[1])
    margin = 5.0
    return (
        float(np.clip(cx, margin, max(nx - 1 - margin, margin))),
        float(np.clip(cy, margin, max(ny - 1 - margin, margin))),
    )


def _fit_primary(image, profile=PROFILE_20MM):
    """Fit from the rough beam centre, then refit with rays from each fitted centre.

    Returns the rough search centre (for the display), the box, the rays used
    in the last round, the geometry and the PONI text.
    """
    image = np.asarray(image, dtype=np.float64)
    search_x, search_y, box = _beam_centre_max_kernel(image)
    cx, cy = search_x, search_y
    n_angles = int(getattr(profile, "n_angles", N_ANGLES) or N_ANGLES)
    angle_lo = float(getattr(profile, "angle_lo_deg", ANGLE_LO))
    angle_hi = float(getattr(profile, "angle_hi_deg", ANGLE_HI))
    angles = np.linspace(angle_lo, angle_hi, max(n_angles, 2))
    geometry = poni_text = None
    rays = []
    orders_text = ",".join(str(v) for v in profile.ring_orders)
    dist_lo, dist_hi = _distance_bounds_m(profile)
    min_good = 3
    for round_index in range(FIT_ROUNDS):
        rays = [_analyse_ray(image, cx, cy, float(angle), profile) for angle in angles]
        usable = [ray for ray in rays if _ray_labels_ok(ray, profile)]
        # Never fall back to mislabelled rays — that blew 2 cm fits out to ~0.8 m.
        if len(usable) < min_good:
            raise RuntimeError(
                "AgBh %s Auto PONI: only %d of %d rays have ring %s spacing "
                "(need ≥ %d). Check the working-distance toggle and that AgBh "
                "rings are visible on PRIMARY."
                % (profile.label, len(usable), len(rays), orders_text, min_good)
            )
        logger.info(
            "AgBh %s fit round %d from centre col %.2f row %.2f: %d of %d rays have ring %s spacing",
            profile.label,
            round_index + 1,
            cx,
            cy,
            len(usable),
            len(rays),
            orders_text,
        )
        geometry, poni_text = _refine_poni(
            _control_points_from_rays(usable, profile),
            cx,
            cy,
            dist_seed_m=profile.dist_seed_m,
        )
        fit = geometry.getFit2D()
        nx, ny = float(fit["centerX"]), float(fit["centerY"])
        dist_m = float(geometry.dist)
        if not (np.isfinite(nx) and np.isfinite(ny) and np.isfinite(dist_m)):
            raise RuntimeError("AgBh %s Auto PONI: refinement returned non-finite geometry" % profile.label)
        if not (dist_lo <= dist_m <= dist_hi):
            raise RuntimeError(
                "AgBh %s Auto PONI: refined distance %.1f mm is outside %.0f–%.0f mm "
                "(seed %.0f mm). Peak picking likely labelled the wrong rings."
                % (
                    profile.label,
                    dist_m * 1e3,
                    dist_lo * 1e3,
                    dist_hi * 1e3,
                    profile.dist_seed_m * 1e3,
                )
            )
        moved = float(np.hypot(nx - cx, ny - cy))
        cx, cy = _clamp_centre(nx, ny, image.shape)
        if moved < FIT_CENTRE_TOL_PX:
            break
    rays = [_analyse_ray(image, cx, cy, float(angle), profile) for angle in angles]
    return search_x, search_y, box, rays, geometry, poni_text


def _store_poni_files(
    owner,
    primary_poni,
    secondary_poni,
    profile=PROFILE_20MM,
    *,
    require_container: bool = True,
):
    """Write PONI beside the technical container, or keep in-memory only."""
    if not isinstance(getattr(owner, "ponis", None), dict):
        owner.ponis = {}
    if not isinstance(getattr(owner, "poni_files", None), dict):
        owner.poni_files = {}

    getter = getattr(owner, "_active_technical_container_path_obj", None)
    container = getter() if callable(getter) else None
    texts = {}
    if isinstance(primary_poni, str) and primary_poni.strip():
        texts["PRIMARY"] = primary_poni
    if isinstance(secondary_poni, str) and secondary_poni.strip():
        texts["SECONDARY"] = secondary_poni

    if container is None:
        if require_container:
            raise RuntimeError("No technical container is open")
        for alias, text in texts.items():
            name = f"{profile.file_tag}_{alias}.poni"
            owner.ponis[alias] = text
            owner.poni_files[alias] = {"path": "", "name": name}
        if texts:
            _cache_accepted_ponis(owner, profile.distance_cm, texts)
        return {}

    folder = Path(container).parent
    folder.mkdir(parents=True, exist_ok=True)
    written = {}
    for alias, text in texts.items():
        path = folder / f"{profile.file_tag}_{alias}.poni"
        path.write_text(text, encoding="utf-8")
        written[alias] = path
    for alias, path in written.items():
        owner.ponis[alias] = path.read_text(encoding="utf-8")
        owner.poni_files[alias] = {"path": str(path), "name": path.name}
    if texts:
        _cache_accepted_ponis(owner, profile.distance_cm, texts)
    sync = getattr(owner, "_sync_active_technical_container_from_table", None)
    if callable(sync):
        sync(show_errors=True)
    return written


def _pixel_readout(raw, row, col):
    if row < 0 or col < 0 or row >= raw.shape[0] or col >= raw.shape[1]:
        return "Outside the image"
    value = raw[row, col]
    if col < CHIP_PX:
        where = f"PRIMARY  x={col}  y={row}"
    elif col < CHIP_PX + combine_gap():
        where = f"gap  x={col}  y={row}"
    else:
        where = f"SECONDARY  x={col - CHIP_PX - combine_gap()}  y={row}"
    if not np.isfinite(value):
        return f"{where}  masked"
    return f"{where}  value={float(value):.6g}"


# I(q) bin width in nm^-1. Setup:
#   "iq_bin_width_nm": 0.05
#   "iq_bin_width_by_distance_cm": {"2": 0.05, "17": 0.01}
# Bin edges sit on multiples of the width so PRIMARY and SECONDARY share edges.
DEFAULT_IQ_BIN_WIDTH_NM = 0.05
_IQ_BIN = {"width": DEFAULT_IQ_BIN_WIDTH_NM}


def iq_bin_width_for_config(config, distance_cm=None):
    """Bin width (nm^-1) for this setup and optional working distance."""
    value = DEFAULT_IQ_BIN_WIDTH_NM
    if isinstance(config, dict) and config.get("iq_bin_width_nm") is not None:
        try:
            value = float(config.get("iq_bin_width_nm"))
        except (TypeError, ValueError):
            value = DEFAULT_IQ_BIN_WIDTH_NM
    table = config.get("iq_bin_width_by_distance_cm") if isinstance(config, dict) else None
    if distance_cm is not None and isinstance(table, dict):
        best = None
        best_delta = None
        for key, raw in table.items():
            try:
                delta = abs(float(key) - float(distance_cm))
                width = float(raw)
            except (TypeError, ValueError):
                continue
            if width <= 0:
                continue
            if best_delta is None or delta < best_delta:
                best_delta = delta
                best = width
        if best is not None and best_delta is not None and best_delta <= 1.0:
            value = best
    if not (value > 0):
        value = DEFAULT_IQ_BIN_WIDTH_NM
    return float(value)


def set_iq_bin_width(config, distance_cm=None):
    """Apply iq_bin_width_nm / iq_bin_width_by_distance_cm. Returns the width used."""
    value = iq_bin_width_for_config(config, distance_cm)
    _IQ_BIN["width"] = value
    return value


def iq_bin_width():
    return float(_IQ_BIN["width"])


def _q_edges(q_min, q_max, width=None):
    """(number of bins, (low, high)) covering q_min..q_max with edges on multiples of width."""
    width = iq_bin_width() if width is None else float(width)
    low = np.floor(float(q_min) / width) * width
    high = np.ceil(float(q_max) / width) * width
    if high <= low:
        high = low + width
    npt = max(1, int(round((high - low) / width)))
    return npt, (float(low), float(low + npt * width))


def _chip_q_range(ai, shape, bad=None):
    """Smallest and largest q (nm^-1) of the chip's usable pixel centres."""
    q = np.asarray(ai.array_from_unit(shape=shape, typ="center", unit="q_nm^-1", scale=True), dtype=float)
    keep = np.isfinite(q)
    if bad is not None and np.shape(bad) == q.shape:
        keep &= ~np.asarray(bad, dtype=bool)
    if not np.any(keep):
        return None
    return float(q[keep].min()), float(q[keep].max())


def _radial_iq(ai, image, npt=1024, mask=None):
    """Azimuthal mean from the fitted beam centre. Same q definition as poni_maker."""
    data = np.asarray(image, dtype=np.float64)
    fit = ai.getFit2D()
    cx = float(fit["centerX"])
    cy = float(fit["centerY"])
    dist = float(ai.dist)
    wavelength = float(ai.wavelength)
    rows, cols = np.indices(data.shape)
    radius_m = np.hypot(cols - cx, rows - cy) * PIXEL_M
    two_theta = np.arctan2(radius_m, dist)
    q = (4.0 * np.pi * np.sin(two_theta * 0.5) / wavelength) * 1e-9
    keep = np.isfinite(data) & np.isfinite(q) & (data > 0)
    if mask is not None and np.shape(mask) == data.shape:
        keep &= ~np.asarray(mask, dtype=bool)
    if not np.any(keep):
        return np.array([]), np.array([])
    q_kept = q[keep]
    values = data[keep]
    # Same fixed-width bins as the main integration (edges on multiples of the width).
    npt, (low, high) = _q_edges(q_kept.min(), q_kept.max())
    edges = np.linspace(low, high, int(npt) + 1)
    bins = np.clip(np.digitize(q_kept, edges) - 1, 0, int(npt) - 1)
    sums = np.bincount(bins, weights=values, minlength=int(npt))
    counts = np.bincount(bins, minlength=int(npt))
    intensity = np.full(int(npt), np.nan, dtype=float)
    good = counts > 0
    intensity[good] = sums[good] / counts[good]
    centers = 0.5 * (edges[:-1] + edges[1:])
    return centers, intensity


def _arrays_from_integrate(result):
    """Same unpack as Sept_26/poni_maker.py: q, intensity = integrate1d(...)."""
    try:
        q, intensity = result
    except ValueError:
        q, intensity = result[0], result[1]
    q = np.asarray(q, dtype=float).reshape(-1)
    intensity = np.asarray(intensity, dtype=float).reshape(-1)
    count = min(q.size, intensity.size)
    return q[:count], intensity[:count]


def _usable_iq(q, intensity):
    if q.size == 0 or intensity.size == 0:
        return False
    return bool(np.any(np.isfinite(q) & np.isfinite(intensity) & (intensity > 0)))


def _integrate_iq(ai, image, mask=None):
    """I(q) the way poni_maker.py plots it. Radial mean if that pair cannot be drawn.

    mask: the detector's bad pixels (True = bad). They, and any NaN pixels, are
    left out of the average instead of being counted as zeros.
    """
    data = np.asarray(image, dtype=np.float64)
    bad = ~np.isfinite(data)
    if mask is not None and np.shape(mask) == data.shape:
        bad |= np.asarray(mask, dtype=bool)
    data = np.where(bad, 0.0, data)
    try:
        # Fixed bin width (setup iq_bin_width_nm), not a fixed number of bins.
        q_range = _chip_q_range(ai, data.shape, bad)
        if q_range is None:
            raise ValueError("no usable pixels for I(q)")
        npt, radial_range = _q_edges(*q_range)
        result = ai.integrate1d(
            data,
            npt,
            unit="q_nm^-1",
            method="csr",
            correctSolidAngle=True,
            radial_range=radial_range,
            mask=bad.astype(np.int8) if bad.any() else None,
        )
        q, intensity = _arrays_from_integrate(result)
        if _usable_iq(q, intensity):
            return q, intensity, ""
        note = (
            f"csr q={q.size} finite={int(np.isfinite(q).sum())} "
            f"Imax={float(np.nanmax(intensity)) if intensity.size else float('nan'):.3g}"
        )
    except Exception as exc:
        note = f"csr: {exc}"
        logger.warning("I(q) csr integration failed", exc_info=True)
    q, intensity = _radial_iq(ai, data, mask=bad)
    good = np.isfinite(q) & np.isfinite(intensity) & (intensity > 0)
    if np.any(good):
        return q[good], intensity[good], ""
    peak = float(np.nanmax(data)) if data.size else float("nan")
    return q, intensity, f"{note}; image max {peak:.3g}"


def _show_result(
    owner,
    primary,
    secondary,
    primary_poni,
    secondary_poni,
    geometry,
    box,
    rays,
    search_center,
    approve=False,
    profile=PROFILE_20MM,
    offset_note="",
):
    from difra.gui.qt_compat import (
        QDialog,
        QDoubleSpinBox,
        QHBoxLayout,
        QLabel,
        QPushButton,
        QSpinBox,
        QVBoxLayout,
    )
    from matplotlib.backends.backend_qt5agg import FigureCanvasQTAgg, NavigationToolbar2QT
    from matplotlib.figure import Figure
    from matplotlib.patches import Rectangle

    from difra.gui.main_window_ext.technical.bad_pixel_mask import (
        apply_display_nans,
        chip_bad_mask,
        combined_bad_mask,
    )

    config = getattr(owner, "config", None)
    raw = combine_detector_images(secondary, primary)
    q, intensity, iq_error = _integrate_iq(geometry, primary, mask=chip_bad_mask("PRIMARY", config))
    q_s = intensity_s = None
    iq_error_s = ""
    if secondary is not None:
        q_s, intensity_s, iq_error_s = _integrate_iq(
            _ai_from_poni(secondary_poni), secondary, mask=chip_bad_mask("SECONDARY", config)
        )
    f2d = geometry.getFit2D()
    f2d_s = _ai_from_poni(secondary_poni).getFit2D()

    dialog = QDialog(owner)
    dialog.setWindowTitle("AgBh PONI at %s" % profile.label)
    dialog.resize(1180, 640)
    layout = QVBoxLayout(dialog)
    figure = Figure(figsize=(11.6, 4.8), dpi=100)
    canvas = FigureCanvasQTAgg(figure)
    toolbar = NavigationToolbar2QT(canvas, dialog)
    layout.addWidget(toolbar)
    grid = figure.add_gridspec(1, 2, width_ratios=[1.15, 1.0], wspace=0.32)
    left = figure.add_subplot(grid[0, 0])
    right = figure.add_subplot(grid[0, 1])
    bad = combined_bad_mask(config)
    shown = apply_display_nans(raw, bad)
    finite = shown[np.isfinite(shown)]
    image_artist = left.imshow(shown, origin="upper", cmap=_hot_cmap(), vmin=0.0, vmax=1.0)

    contrast = QHBoxLayout()
    contrast.addWidget(QLabel("Min %"))
    min_pct = QSpinBox()
    min_pct.setRange(0, 99)
    min_pct.setValue(10)
    contrast.addWidget(min_pct)
    contrast.addWidget(QLabel("Max %"))
    max_pct = QSpinBox()
    max_pct.setRange(1, 100)
    max_pct.setValue(99)
    contrast.addWidget(max_pct)
    contrast.addStretch(1)
    layout.addLayout(contrast)

    def _apply_contrast():
        low_pct = min(int(min_pct.value()), int(max_pct.value()) - 1)
        high_pct = max(int(max_pct.value()), low_pct + 1)
        if finite.size == 0:
            return
        low = float(np.percentile(finite, low_pct))
        high = float(np.percentile(finite, high_pct))
        if high <= low:
            high = low + 1.0
        image_artist.set_clim(low, high)
        canvas.draw_idle()

    min_pct.valueChanged.connect(_apply_contrast)
    max_pct.valueChanged.connect(_apply_contrast)
    _apply_contrast()
    r0, c0, r1, c1 = box
    left.add_patch(
        Rectangle(
            (c0 - 0.5, r0 - 0.5),
            c1 - c0,
            r1 - r0,
            fill=False,
            edgecolor="cyan",
            lw=1.2,
        )
    )
    search_x, search_y = search_center
    left.plot([search_x], [search_y], marker="+", color="cyan", markersize=12, markeredgewidth=1.6)
    left.plot(
        [float(f2d["centerX"])],
        [float(f2d["centerY"])],
        marker="x",
        color="lime",
        markersize=8,
        markeredgewidth=1.4,
    )
    import matplotlib

    try:
        sample = matplotlib.colormaps["viridis"]
    except Exception:
        sample = matplotlib.cm.get_cmap("viridis")
    colors = [sample(t) for t in np.linspace(0.15, 0.9, max(len(rays), 1))]
    for ray, color in zip(rays, colors):
        on_chip = (
            (ray.xs >= 0)
            & (ray.xs <= CHIP_PX - 1)
            & (ray.ys >= 0)
            & (ray.ys <= CHIP_PX - 1)
        )
        left.plot(ray.xs[on_chip], ray.ys[on_chip], color=color, lw=0.9, alpha=0.9)
        if ray.peak_x.size:
            left.plot(
                ray.peak_x,
                ray.peak_y,
                "o",
                color=color,
                markersize=4.5,
                markeredgecolor="white",
                markeredgewidth=0.4,
            )
    sec_cx = float(f2d_s["centerX"])
    sec_cy = float(f2d_s["centerY"])
    if 0 <= sec_cx < CHIP_PX and 0 <= sec_cy < shown.shape[0]:
        left.plot(
            [CHIP_PX + combine_gap() + sec_cx],
            [sec_cy],
            marker="x",
            color="lime",
            markersize=8,
            markeredgewidth=1.4,
        )
    masked_count = int(np.count_nonzero(bad)) if bad is not None else 0
    mask_note = f"{masked_count} bad pixels masked" if masked_count else "bad-pixel mask off"
    left.set_title(f"PRIMARY    gap    SECONDARY\n{mask_note}")
    left.set_xticks([])
    left.set_yticks([])

    def _format_coord(x, y):
        if x is None or y is None:
            return ""
        return _pixel_readout(raw, int(np.rint(y)), int(np.rint(x)))

    left.format_coord = _format_coord

    draw_iq_axes(
        right,
        q,
        intensity,
        q_s,
        intensity_s,
        iq_error,
        iq_error_s,
        primary_poni,
        distance_cm=profile.distance_cm,
        fitted_ring_indices=profile.ring_indices,
    )
    x_lo, x_hi = right.get_xlim()
    y_lo, y_hi = right.get_ylim()

    def _limit_box(value, step):
        box = QDoubleSpinBox()
        box.setRange(-1.0e12, 1.0e12)
        box.setDecimals(6)
        box.setSingleStep(step)
        box.setKeyboardTracking(False)
        box.setValue(float(value))
        return box

    limits = QHBoxLayout()
    limits.addWidget(QLabel("X min"))
    x_min_box = _limit_box(x_lo, 0.1)
    limits.addWidget(x_min_box)
    limits.addWidget(QLabel("X max"))
    x_max_box = _limit_box(x_hi, 0.1)
    limits.addWidget(x_max_box)
    limits.addWidget(QLabel("Y min"))
    y_min_box = _limit_box(y_lo, max(abs(y_lo) * 0.1, 1.0))
    limits.addWidget(y_min_box)
    limits.addWidget(QLabel("Y max"))
    y_max_box = _limit_box(y_hi, max(abs(y_hi) * 0.1, 1.0))
    limits.addWidget(y_max_box)
    from difra.gui.qt_compat import QCheckBox

    log_box = QCheckBox("Log y")
    log_box.setChecked(True)
    log_box.setToolTip("I(q) y axis: log (ticked) or linear.")
    limits.addWidget(log_box)
    limits.addStretch(1)

    def _set_log_y(checked):
        x0, x1 = right.get_xlim()
        draw_iq_axes(right, q, intensity, q_s, intensity_s, iq_error, iq_error_s, primary_poni, log_y=bool(checked))
        right.set_xlim(x0, x1)
        new_lo, new_hi = right.get_ylim()
        for box, value in ((y_min_box, new_lo), (y_max_box, new_hi)):
            box.blockSignals(True)
            box.setValue(float(value))
            box.blockSignals(False)
        canvas.draw_idle()

    log_box.toggled.connect(_set_log_y)

    def _apply_plot_limits():
        x0 = float(x_min_box.value())
        x1 = float(x_max_box.value())
        y0 = float(y_min_box.value())
        y1 = float(y_max_box.value())
        if x1 <= x0:
            x1 = x0 + 0.1
        if y1 <= y0:
            y1 = y0 + abs(y0) * 0.1 + 1.0
        right.set_yscale("log" if (log_box.isChecked() and y0 > 0.0) else "linear")
        right.set_xlim(x0, x1)
        right.set_ylim(y0, y1)
        canvas.draw_idle()

    for box in (x_min_box, x_max_box, y_min_box, y_max_box):
        box.editingFinished.connect(_apply_plot_limits)
        box.valueChanged.connect(_apply_plot_limits)

    figure.subplots_adjust(left=0.05, right=0.98, top=0.88, bottom=0.16, wspace=0.32)
    canvas.setMinimumSize(1080, 440)
    layout.addLayout(limits)
    layout.addWidget(canvas)
    readout = QLabel("Move the cursor over a pixel to read its value. Use the toolbar to zoom.")
    layout.addWidget(readout)

    def _on_move(event):
        if event.inaxes is not left or event.xdata is None or event.ydata is None:
            return
        readout.setText(_pixel_readout(raw, int(np.rint(event.ydata)), int(np.rint(event.xdata))))

    canvas.mpl_connect("motion_notify_event", _on_move)
    if not approve:
        close = QPushButton("Close")
        close.clicked.connect(dialog.accept)
        layout.addWidget(close)
        dialog.exec_()
        return True
    buttons = QHBoxLayout()
    buttons.addWidget(QLabel(
        "Check the fitted rings and centre before the samples are measured.%s" % (offset_note or "")
    ))
    buttons.addStretch(1)
    reject = QPushButton("Reject")
    accept = QPushButton("Accept PONI")
    accept.setDefault(True)
    reject.clicked.connect(dialog.reject)
    accept.clicked.connect(dialog.accept)
    buttons.addWidget(reject)
    buttons.addWidget(accept)
    layout.addLayout(buttons)
    return dialog.exec_() == QDialog.Accepted


def build_agbh_poni_from_images(
    owner,
    primary,
    secondary=None,
    notify_if_skipped: bool = False,
    require_approval: bool = False,
    dialog_title: str = "Auto PONI",
    distance_cm=None,
    *,
    require_container: bool = True,
    prefer_working_distance: bool = False,
) -> bool:
    """Fit PONI from PRIMARY/SECONDARY arrays treated as AgBh (2 cm or 17 cm).

    With require_approval, the result window has Accept/Reject and the return
    value is the operator's answer.

    distance_cm: explicit fit distance. Otherwise uses the working-distance
    toggle (if prefer_working_distance) or the open technical container.
    require_container=False stores PONI in memory only (Distance check).
    """
    from difra.gui.qt_compat import QApplication, QMessageBox, Qt

    if distance_cm is None and prefer_working_distance:
        distance_cm = _working_distance_cm(owner)
    if distance_cm is None:
        distance_cm = _container_distance_cm(owner)
    profile = fit_profile_for_distance(distance_cm, getattr(owner, "config", None))
    if profile is None:
        if hasattr(owner, "_log_technical_event"):
            owner._log_technical_event(
                f"AgBh PONI fit skipped: distance is {distance_cm} cm "
                "(supported: 2 cm / 20 mm, 17 cm)"
            )
        if notify_if_skipped:
            shown = "unknown" if distance_cm is None else f"{float(distance_cm):.2f} cm"
            QMessageBox.information(
                owner,
                dialog_title,
                "%s fits AgBh at 2 cm (20 mm) or 17 cm.\n"
                "Selected distance is %s.\n"
                "Set the 2 cm / 17 cm toggle (or open a matching technical container)."
                % (dialog_title, shown),
            )
        return False

    if primary is None:
        QMessageBox.warning(owner, dialog_title, "No PRIMARY image to fit.")
        return False

    app = QApplication.instance()
    if app is not None:
        app.setOverrideCursor(Qt.WaitCursor)
    try:
        from difra.gui.main_window_ext.technical.bad_pixel_mask import (
            chip_bad_mask,
            zero_bad_pixels,
        )

        config = getattr(owner, "config", None)
        primary = zero_bad_pixels(
            np.asarray(primary, dtype=np.float64), chip_bad_mask("PRIMARY", config)
        )
        if secondary is not None:
            secondary = zero_bad_pixels(
                np.asarray(secondary, dtype=np.float64), chip_bad_mask("SECONDARY", config)
            )
        search_x, search_y, box, rays, geometry, primary_poni = _fit_primary(primary, profile)
        d1, d2, d_dist = secondary_delta_m(config, profile.distance_cm)
        offset_note = ""
        if secondary is not None:
            q_p, i_p, _iq_err = _integrate_iq(
                geometry, primary, mask=chip_bad_mask("PRIMARY", config)
            )
            peaks = _curve_peaks(q_p, i_p) if _usable_iq(q_p, i_p) else np.array([])
            d2, score = _search_secondary_poni2(
                peaks, secondary, primary_poni, d1, d2, d_dist, config
            )
            if score is not None:
                offset_note = " SECONDARY Poni2 %.3f mm, peaks within %.3f nm^-1." % (d2 * 1e3, score)
        secondary_poni = _secondary_from_primary(primary_poni, d1, d2, d_dist)
        previous_ponis = dict(getattr(owner, "ponis", None) or {})
        _store_poni_files(
            owner,
            primary_poni,
            secondary_poni,
            profile,
            require_container=require_container,
        )
        if hasattr(owner, "_log_technical_event"):
            owner._log_technical_event(
                f"{profile.label} AgBh PONI stored for PRIMARY and SECONDARY "
                f"(seed={profile.dist_seed_m:.3f} m, rings={profile.ring_orders}, "
                f"dPoni1={d1:.6g} m, dPoni2={d2:.10g} m, "
                f"dDistance={d_dist:.6g} m)"
            )
    except Exception as exc:
        logger.error("%s AgBh PONI fit failed: %s", profile.label, exc, exc_info=True)
        if hasattr(owner, "_log_technical_event"):
            owner._log_technical_event(f"{profile.label} AgBh PONI fit failed: {exc}")
        QMessageBox.warning(
            owner,
            dialog_title,
            "The AgBh frame could not be fitted into PONI files:\n\n"
            f"{exc}",
        )
        return False
    finally:
        if app is not None:
            app.restoreOverrideCursor()

    try:
        accepted = _show_result(
            owner,
            primary,
            secondary,
            primary_poni,
            secondary_poni,
            geometry,
            box,
            rays,
            (search_x, search_y),
            approve=require_approval,
            profile=profile,
            offset_note=offset_note,
        )
    except Exception as exc:
        logger.warning("AgBh PONI display failed: %s", exc, exc_info=True)
        if hasattr(owner, "_log_technical_event"):
            owner._log_technical_event(f"AgBh PONI display failed: {exc}")
        # Without the window the operator cannot check the fit.
        accepted = not require_approval
    if require_approval and accepted:
        try:
            _remember_secondary_delta(owner, profile.distance_cm, d1, d2, d_dist)
            remember_accepted_ponis(owner, profile.distance_cm, primary_poni, secondary_poni)
        except Exception:
            logger.exception("Could not store the accepted PONI")
    elif require_approval and not accepted:
        restored = False
        apply = getattr(owner, "_apply_ponis_for_working_distance", None)
        if callable(apply):
            try:
                restored = bool(apply(profile.distance_cm))
            except Exception:
                logger.warning("Could not restore the last accepted PONI", exc_info=True)
        if not restored:
            owner.ponis = previous_ponis
    if require_approval and hasattr(owner, "_log_technical_event"):
        owner._log_technical_event("AgBh PONI %s by operator" % ("accepted" if accepted else "rejected"))
    return bool(accepted)


def build_agbh_poni_after_capture(
    owner,
    notify_if_skipped: bool = False,
    require_approval: bool = False,
    distance_cm=None,
    *,
    prefer_working_distance: bool = False,
) -> bool:
    """Make both PONI files from stored AgBh frames (2 cm / 20 mm or 17 cm).

    Pass distance_cm (e.g. from Scan Disk) so the fit profile matches the AgBh
    just recorded; otherwise the open technical container / working-distance
    toggle is used.
    """
    from difra.gui.qt_compat import QMessageBox

    try:
        primary, secondary = _load_agbh_images(owner)
    except Exception as exc:
        if notify_if_skipped:
            QMessageBox.warning(owner, "Auto PONI", str(exc))
        elif hasattr(owner, "_log_technical_event"):
            owner._log_technical_event("AgBh PONI skipped: %s" % exc)
        return False
    return build_agbh_poni_from_images(
        owner,
        primary,
        secondary,
        notify_if_skipped=notify_if_skipped,
        require_approval=require_approval,
        dialog_title="Auto PONI",
        distance_cm=distance_cm,
        prefer_working_distance=prefer_working_distance,
    )
