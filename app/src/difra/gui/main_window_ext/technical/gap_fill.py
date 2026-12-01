"""Mirror-fill the PRIMARY|gap|SECONDARY strip and score fill angles.

Used by Disk Viewer (and mirrors the standalone first_point_view tool).
"""

from __future__ import annotations

import numpy as np
from scipy.ndimage import map_coordinates

from difra.gui.main_window_ext.technical.bad_pixel_mask import CHIP_PX

DEFAULT_ANGLE_DEG = 90.0
DEFAULT_OUTER_R_PX = 100.0
DEFAULT_INNER_R_PX = 30.0
DEFAULT_WIDEN_STRIP = True
DEFAULT_STRIP_PAD_PX = 5


def beam_centre_px(poni_text):
    """Fit2D centre (x=column, y=row) for one chip, from its PONI."""
    from difra.gui.main_window_ext.technical.agbh_20mm_poni import _ai_from_poni

    fit = _ai_from_poni(poni_text).getFit2D()
    return float(fit["centerX"]), float(fit["centerY"])


def mask_gap(frame, gap, pad_px=0):
    """Mask the detector gap, optionally widened by pad_px on each side."""
    out = np.asarray(frame, dtype=float).copy()
    cols = out.shape[1]
    pad = max(0, int(pad_px))
    left = max(0, CHIP_PX - pad)
    right = min(cols, CHIP_PX + int(gap) + pad)
    if right > left:
        out[:, left:right] = np.nan
    return out


def mirror_sample(frame, cx, cy, angle_deg):
    """Sample frame mirrored across the line through (cx, cy) at angle_deg.

    angle_deg is the direction of the mirror line from +x (columns), so 90° is
    a vertical line (left-right flip). Returns (mirrored, in_bounds).
    """
    frame = np.asarray(frame, dtype=float)
    rows, cols = frame.shape
    yy, xx = np.mgrid[0:rows, 0:cols]
    angle = np.deg2rad(float(angle_deg))
    dx = np.cos(angle)
    dy = np.sin(angle)
    vx = xx - float(cx)
    vy = yy - float(cy)
    proj = vx * dx + vy * dy
    qx = float(cx) + proj * dx
    qy = float(cy) + proj * dy
    src_x = 2.0 * qx - xx
    src_y = 2.0 * qy - yy
    in_bounds = (src_x >= 0.0) & (src_x <= cols - 1.0) & (src_y >= 0.0) & (src_y <= rows - 1.0)
    numeric = np.where(np.isfinite(frame), frame, 0.0)
    mirrored = map_coordinates(numeric, [src_y, src_x], order=1, mode="constant", cval=np.nan)
    source_ok = map_coordinates(
        np.isfinite(frame).astype(float), [src_y, src_x], order=0, mode="constant", cval=0.0
    ) > 0.5
    mirrored = np.asarray(mirrored, dtype=float)
    mirrored[~in_bounds | ~source_ok] = np.nan
    return mirrored, in_bounds


def fill_dark_by_mirrors(frame, cx, cy, angle_deg, dark_max=0.0):
    """Fill dark / missing pixels from mirrors at angle_deg and angle_deg + 90°.

    A pixel is dark if it is non-finite or <= dark_max. Where a mirror partner
    is bright (finite and > dark_max), that value is used. If both angles give
    a bright partner, the mean of the two is used.
    """
    frame = np.asarray(frame, dtype=float)
    dark = ~np.isfinite(frame) | (frame <= float(dark_max))
    filled = frame.copy()
    total = np.zeros(frame.shape, dtype=float)
    count = np.zeros(frame.shape, dtype=np.int16)
    for angle in (float(angle_deg), float(angle_deg) + 90.0):
        mirrored, _in_bounds = mirror_sample(frame, cx, cy, angle)
        donor = dark & np.isfinite(mirrored) & (mirrored > float(dark_max))
        total[donor] += mirrored[donor]
        count[donor] += 1
    use = count > 0
    filled[use] = total[use] / count[use]
    return filled, use


def _ring_coords(frame, cx, cy, outer_r, inner_r):
    """(ys, xs, values, score_frame, score_finite) for the scoring annulus."""
    frame = np.asarray(frame, dtype=float)
    rows, cols = frame.shape
    yy, xx = np.mgrid[0:rows, 0:cols]
    dist2 = (xx - float(cx)) ** 2 + (yy - float(cy)) ** 2
    outer = float(outer_r)
    inner = min(float(inner_r), outer)
    ring = (dist2 <= outer ** 2) & (dist2 > inner ** 2)
    finite = np.isfinite(frame)
    use = ring & finite
    if not np.any(use):
        return (
            np.array([], dtype=float),
            np.array([], dtype=float),
            np.array([], dtype=float),
            np.where(finite, frame, 0.0),
            finite.astype(float),
        )
    ys, xs = np.nonzero(use)
    return (
        ys.astype(float),
        xs.astype(float),
        frame[ys, xs],
        np.where(finite, frame, 0.0),
        finite.astype(float),
    )


def mean_abs_score(frame, cx, cy, angle_deg, outer_r, inner_r, ring_cache=None):
    """mean(|I - mirror(I)|) using only ring pixels."""
    if ring_cache is None:
        ys, xs, values, score_frame, score_finite = _ring_coords(frame, cx, cy, outer_r, inner_r)
    else:
        ys, xs, values, score_frame, score_finite = ring_cache
    if values.size == 0:
        return None
    rows, cols = np.asarray(frame).shape
    rad = np.deg2rad(float(angle_deg))
    dx = np.cos(rad)
    dy = np.sin(rad)
    vx = xs - float(cx)
    vy = ys - float(cy)
    proj = vx * dx + vy * dy
    src_x = 2.0 * (float(cx) + proj * dx) - xs
    src_y = 2.0 * (float(cy) + proj * dy) - ys
    in_bounds = (src_x >= 0.0) & (src_x <= cols - 1.0) & (src_y >= 0.0) & (src_y <= rows - 1.0)
    mirrored = map_coordinates(score_frame, [src_y, src_x], order=1, mode="constant", cval=np.nan)
    source_ok = map_coordinates(score_finite, [src_y, src_x], order=0, mode="constant", cval=0.0) > 0.5
    good = in_bounds & source_ok & np.isfinite(mirrored)
    if not np.any(good):
        return None
    return float(np.mean(np.abs(values[good] - mirrored[good])))


def _wrap_angle(angle):
    return int(angle) % 180


def find_best_angle(frame, cx, cy, outer_r, inner_r):
    """Coarse-to-fine on ring pixels: 10° → 5° → 1°. Returns (angle_deg, score) or (None, None)."""
    cache = _ring_coords(frame, cx, cy, outer_r, inner_r)
    if cache[2].size == 0:
        return None, None

    def score_angles(angles):
        best_angle = None
        best_score = None
        seen = set()
        for raw in angles:
            angle = _wrap_angle(raw)
            if angle in seen:
                continue
            seen.add(angle)
            score = mean_abs_score(frame, cx, cy, float(angle), outer_r, inner_r, ring_cache=cache)
            if score is not None and (best_score is None or score < best_score):
                best_score = score
                best_angle = angle
        return best_angle, best_score

    best_angle, best_score = score_angles(range(0, 180, 10))
    if best_angle is None:
        return None, None
    mid_angle, mid_score = score_angles(range(best_angle - 10, best_angle + 11, 5))
    if mid_angle is not None and (best_score is None or mid_score < best_score):
        best_angle, best_score = mid_angle, mid_score
    fine_angle, fine_score = score_angles(range(best_angle - 5, best_angle + 6, 1))
    if fine_angle is not None and (best_score is None or fine_score < best_score):
        best_angle, best_score = fine_angle, fine_score
    return best_angle, best_score


def wide_poni_text(primary_poni, height, width):
    """Primary PONI with Detector_config max_shape set to the combined image size."""
    height = int(height)
    width = int(width)
    config = (
        'Detector_config: {"pixel1": 5.5e-05, "pixel2": 5.5e-05, '
        '"max_shape": [%d, %d], "orientation": 3}' % (height, width)
    )
    out = []
    replaced = False
    for raw in str(primary_poni or "").splitlines():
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


def mean_along_line(frame, cx, cy, angle_deg, outer_r=None, inner_r=None, n=512):
    """Mean finite pixel value along the mirror line, only between inner_r and outer_r.

    Samples with radius <= inner_r or > outer_r are ignored. If outer_r / inner_r
    are omitted, the whole in-bounds line is used (legacy behaviour).
    """
    frame = np.asarray(frame, dtype=float)
    rows, cols = frame.shape
    rad = np.deg2rad(float(angle_deg))
    dx = np.cos(rad)
    dy = np.sin(rad)
    ts = []
    if abs(dx) > 1e-12:
        ts.extend(((0.0 - float(cx)) / dx, (cols - 1.0 - float(cx)) / dx))
    if abs(dy) > 1e-12:
        ts.extend(((0.0 - float(cy)) / dy, (rows - 1.0 - float(cy)) / dy))
    if not ts:
        return None
    t = np.linspace(min(ts), max(ts), int(n))
    xs = float(cx) + t * dx
    ys = float(cy) + t * dy
    in_bounds = (xs >= 0.0) & (xs <= cols - 1.0) & (ys >= 0.0) & (ys <= rows - 1.0)
    if outer_r is not None or inner_r is not None:
        dist = np.hypot(xs - float(cx), ys - float(cy))
        outer = float(outer_r) if outer_r is not None else float("inf")
        inner = float(inner_r) if inner_r is not None else 0.0
        if inner > outer:
            inner = outer
        in_bounds = in_bounds & (dist > inner) & (dist <= outer)
    if not np.any(in_bounds):
        return None
    xs = xs[in_bounds]
    ys = ys[in_bounds]
    numeric = np.where(np.isfinite(frame), frame, 0.0)
    values = map_coordinates(numeric, [ys, xs], order=1, mode="constant", cval=np.nan)
    source_ok = map_coordinates(
        np.isfinite(frame).astype(float), [ys, xs], order=0, mode="constant", cval=0.0
    ) > 0.5
    good = source_ok & np.isfinite(values)
    if not np.any(good):
        return None
    return float(np.mean(values[good]))


def brighter_mirror_angle(frame, cx, cy, angle_deg, outer_r=None, inner_r=None):
    """Pick angle or angle+90° with the higher mean along the line (ring only).

    Means use pixels with inner_r < r <= outer_r when those radii are given
    (same ring as gap-fill scoring). Returns (chosen_angle_deg, mean0, mean1).
    """
    a0 = float(angle_deg) % 180.0
    a1 = (a0 + 90.0) % 180.0
    m0 = mean_along_line(frame, cx, cy, a0, outer_r=outer_r, inner_r=inner_r)
    m1 = mean_along_line(frame, cx, cy, a1, outer_r=outer_r, inner_r=inner_r)
    if m0 is None and m1 is None:
        return a0, None, None
    if m1 is None or (m0 is not None and m0 >= m1):
        return a0, m0, m1
    return a1, m0, m1


def default_settings():
    return {
        "angle": DEFAULT_ANGLE_DEG,
        "outer": DEFAULT_OUTER_R_PX,
        "inner": DEFAULT_INNER_R_PX,
        "widen": DEFAULT_WIDEN_STRIP,
        "pad": DEFAULT_STRIP_PAD_PX,
    }
