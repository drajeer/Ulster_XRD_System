"""Work out the PRIMARY/SECONDARY detector gap from diffraction rings, then
measure how circular the rings are.

A SECONDARY pixel (x, y) sits at (x + width + gap, y + dy) in PRIMARY
coordinates, where width is the PRIMARY width in pixels.

From the command line this still reads the latest acq_*_PRIMARY.tiff /
acq_*_SECONDARY.tiff pair on the Desktop (PRIMARY is the left detector):

    py -3 ring_gap_fit.py
    py -3 ring_gap_fit.py 20261023_163015
    py -3 ring_gap_fit.py --gap 43

The Diffra Settings action calls run_fit() with the frames it just acquired
and the setup's detector_gap_px as the starting gap.
"""

import glob
import os
import sys

import numpy as np
import tifffile
from scipy.ndimage import gaussian_filter, map_coordinates, median_filter
from scipy.optimize import least_squares
from scipy.signal import find_peaks
import matplotlib.pyplot as plt
from matplotlib.figure import Figure
from matplotlib.patches import Circle

PIXEL_UM = 55.0          # MiniPIX / Timepix pixel pitch
START_GAP = 43.0         # gap used when the command line does not pass --gap
MIN_RING_RADIUS = 50     # ignore the beam spot
BAND = 12                # search +/- this many px around each ring radius
ANGLE_STEP_DEG = 0.5
RADIAL_STEP = 0.25
MIN_SNR = 4.0
OUTLIER_SIGMA = 3.0
ITERATIONS = 4
MIN_ELLIPSE_ARC = 90     # degrees of ring needed before fitting an ellipse


def desktop_dir():
    candidates = [
        os.path.join(os.environ.get('OneDrive', ''), 'Desktop'),
        os.path.join(os.path.expanduser('~'), 'OneDrive', 'Desktop'),
        os.path.join(os.path.expanduser('~'), 'Desktop'),
    ]
    for path in candidates:
        if os.path.isdir(path):
            return path
    raise FileNotFoundError('Could not find the Desktop folder')


def find_pair(folder, stamp=None):
    pattern = f'*{stamp}*_PRIMARY.tif*' if stamp else '*_PRIMARY.tif*'
    primaries = glob.glob(os.path.join(folder, pattern))
    if not primaries:
        raise FileNotFoundError(f'No {pattern} in {folder}')
    primary = max(primaries, key=os.path.getmtime)
    secondary = primary.replace('_PRIMARY', '_SECONDARY')
    if not os.path.exists(secondary):
        raise FileNotFoundError(f'Missing {os.path.basename(secondary)}')
    return primary, secondary


def load_image(path):
    image = np.squeeze(tifffile.imread(path)).astype(np.float32)
    if image.ndim != 2:
        raise ValueError(f'{os.path.basename(path)} has unexpected shape: {image.shape}')
    return image


def prepare(image):
    """Median filter removes hot pixels, Gaussian smooths the ring profile."""
    return gaussian_filter(median_filter(image, size=3), 1.0)


# ---------------------------------------------------------------- geometry

def to_primary(x, y, det, width, gap, dy):
    """Detector pixel coordinates -> PRIMARY coordinates."""
    return x + det * (width + gap), y + det * dy


def radial_profile(images, width, cx, cy, gap, dy, rmax):
    total = np.zeros(rmax + 1)
    count = np.zeros(rmax + 1)
    for det, img in enumerate(images):
        yy, xx = np.mgrid[:img.shape[0], :img.shape[1]]
        X, Y = to_primary(xx, yy, det, width, gap, dy)
        r = np.rint(np.hypot(X - cx, Y - cy)).astype(int).ravel()
        keep = r <= rmax
        total += np.bincount(r[keep], img.ravel()[keep], rmax + 1)
        count += np.bincount(r[keep], minlength=rmax + 1)
    return total / np.maximum(count, 1), count


def find_rings(images, width, cx, cy, gap, dy):
    rmax = int(np.hypot(2 * width + gap, images[0].shape[0]))
    profile, count = radial_profile(images, width, cx, cy, gap, dy, rmax)
    profile[count < 20] = 0
    peaks, _ = find_peaks(profile, distance=3 * BAND,
                          prominence=0.4 * np.maximum(profile, 1e-6))
    peaks = [p for p in peaks if p >= MIN_RING_RADIUS]
    # prominence must also clear the slowly varying background
    good = []
    for p in peaks:
        lo = profile[max(p - 2 * BAND, 0):p - BAND // 2]
        hi = profile[p + BAND // 2:p + 2 * BAND]
        base = np.median(np.concatenate([lo, hi])) if len(lo) + len(hi) else 0
        if profile[p] > 1.5 * base:
            good.append(float(p))
    return good


def extract_points(smooth, cx, cy, r0):
    """Peak radius along rays from (cx, cy) in this detector's coordinates."""
    h, w = smooth.shape
    angles = np.deg2rad(np.arange(0, 360, ANGLE_STEP_DEG))
    radii = np.arange(max(r0 - BAND, 1.0), r0 + BAND + 1e-9, RADIAL_STEP)
    xs = cx + np.outer(np.cos(angles), radii)
    ys = cy + np.outer(np.sin(angles), radii)
    ok = (xs >= 0) & (xs <= w - 1) & (ys >= 0) & (ys <= h - 1)
    profiles = map_coordinates(smooth, [ys.ravel(), xs.ravel()], order=1,
                               mode='nearest').reshape(xs.shape)
    px, py = [], []
    for i in range(len(angles)):
        m = ok[i]
        if m.sum() < 8:
            continue
        p = np.where(m, profiles[i], -np.inf)
        k = int(np.argmax(p))
        if k == 0 or k == len(p) - 1 or not (m[k - 1] and m[k + 1]):
            continue
        # background from the outer fifth of the band on each side of the peak
        valid = np.flatnonzero(m)
        edge = max(len(valid) // 5, 2)
        bg = max(np.median(profiles[i][valid[:edge]]), np.median(profiles[i][valid[-edge:]]))
        if p[k] - bg < MIN_SNR * np.sqrt(max(bg, 1.0)):
            continue
        denom = p[k - 1] - 2 * p[k] + p[k + 1]
        offset = 0.5 * (p[k - 1] - p[k + 1]) / denom if denom < 0 else 0.0
        r = radii[k] + offset * RADIAL_STEP
        px.append(cx + r * np.cos(angles[i]))
        py.append(cy + r * np.sin(angles[i]))
    return np.array(px), np.array(py)


def collect_points(smooths, width, params, radii):
    cx, cy, gap, dy = params
    xs, ys, dets, rings = [], [], [], []
    for det, smooth in enumerate(smooths):
        # ring centre expressed in this detector's own pixel coordinates
        dcx = cx - det * (width + gap)
        dcy = cy - det * dy
        for k, r in enumerate(radii):
            x, y = extract_points(smooth, dcx, dcy, r)
            xs.append(x)
            ys.append(y)
            dets.append(np.full(len(x), det))
            rings.append(np.full(len(x), k))
    if not xs or not any(len(x) for x in xs):
        raise RuntimeError('No ring points found')
    return (np.concatenate(xs), np.concatenate(ys),
            np.concatenate(dets), np.concatenate(rings))


def joint_fit(x, y, det, ring, width, n_rings, start, fit_offset):
    """Params: cx, cy, gap, dy, R_0..R_n. Returns params, residuals, keep, stderr."""
    free = np.ones(len(start), dtype=bool)
    if not fit_offset:
        free[2:4] = False
    free[4:] = [np.any(ring == k) for k in range(n_rings)]

    def full(p):
        q = start.copy()
        q[free] = p
        return q

    def residual(p, keep):
        q = full(p)
        X, Y = to_primary(x, y, det, width, q[2], q[3])
        return (np.hypot(X - q[0], Y - q[1]) - q[4 + ring])[keep]

    everything = np.ones(len(x), dtype=bool)
    keep = everything
    p = start[free]
    for _ in range(2):
        p = least_squares(lambda v: residual(v, keep), p).x
        res = residual(p, everything)
        scale = 1.4826 * np.median(np.abs(res)) + 1e-6
        keep = np.abs(res) < OUTLIER_SIGMA * scale
    sol = least_squares(lambda v: residual(v, keep), p)
    res = residual(sol.x, everything)

    dof = max(keep.sum() - free.sum(), 1)
    cov = np.linalg.pinv(sol.jac.T @ sol.jac) * (res[keep] ** 2).sum() / dof
    err = np.full(len(start), np.nan)
    err[free] = np.sqrt(np.diag(cov))
    return full(sol.x), res, keep, err


def fit_ellipse(X, Y, cx, cy, r):
    """Ellipse with free centre. Returns (x0, y0, a, b, phi_deg, rms)."""
    def residual(q):
        x0, y0, a, b, phi = q
        u0, v0 = X - x0, Y - y0
        u = u0 * np.cos(phi) + v0 * np.sin(phi)
        v = -u0 * np.sin(phi) + v0 * np.cos(phi)
        t = np.arctan2(v, u)
        return np.hypot(u, v) - a * b / np.sqrt((b * np.cos(t)) ** 2 + (a * np.sin(t)) ** 2)

    q = least_squares(residual, [cx, cy, r * 1.01, r * 0.99, 0.3]).x
    if q[3] > q[2]:
        q[2], q[3] = q[3], q[2]
        q[4] += np.pi / 2
    phi = np.rad2deg((q[4] + np.pi / 2) % np.pi - np.pi / 2)
    return q[0], q[1], q[2], q[3], phi, float(np.sqrt(np.mean(residual(q) ** 2)))


def coverage_deg(angles, step=ANGLE_STEP_DEG):
    """Degrees of the circle that have ring points."""
    bins = np.unique(np.floor(np.asarray(angles) % 360 / step))
    return len(bins) * step


class FitResult:
    """Numbers and arrays from one joint ring fit."""

    def __init__(self, **fields):
        self.__dict__.update(fields)


def run_fit(images, start_gap, name="acquired"):
    """Fit PRIMARY and SECONDARY frames. start_gap is the setup gap, in pixels.

    images is (primary, secondary). Returns a FitResult. Does not show a plot.
    """
    images = [np.asarray(img, dtype=np.float32) for img in images]
    if len(images) != 2 or any(img.ndim != 2 for img in images):
        raise ValueError("Need one PRIMARY and one SECONDARY image")
    smooths = [prepare(img) for img in images]
    width = images[0].shape[1]
    start_gap = float(start_gap)

    # Start: centroid of the beam spot on PRIMARY, combined-image geometry.
    spot = smooths[0] >= np.percentile(smooths[0], 99.5)
    yy, xx = np.nonzero(spot)
    if xx.size == 0:
        raise RuntimeError("No beam spot on PRIMARY")
    params = np.array([xx.mean(), yy.mean(), start_gap, 0.0])

    # Refine the centre on PRIMARY alone, then fit everything together.
    radii = find_rings(images[:1], width, *params)
    if not radii:
        raise RuntimeError("No rings found on PRIMARY")
    x = y = det = ring = res = keep = err = None
    for fit_offset in (False, True, True, True)[:ITERATIONS]:
        src = smooths if fit_offset else smooths[:1]
        x, y, det, ring = collect_points(src, width, params, radii)
        start = np.concatenate([params, radii])
        q, res, keep, err = joint_fit(x, y, det, ring, width, len(radii), start, fit_offset)
        params, radii = q[:4], list(q[4:])
        if not fit_offset:
            radii = find_rings([smooths[0], smooths[1]], width, *params) or radii

    cx, cy, gap, dy = params
    X, Y = to_primary(x, y, det, width, gap, dy)
    angles = np.rad2deg(np.arctan2(Y - cy, X - cx)) % 360

    lines = [
        "Detector offset (SECONDARY relative to PRIMARY, %d points, %d rings)"
        % (int(keep.sum()), len(radii)),
        "  gap = %.2f ± %.2f px  = %.3f ± %.3f mm   (started from %.0f px)"
        % (
            gap, err[2], gap * PIXEL_UM / 1000, err[2] * PIXEL_UM / 1000, start_gap,
        ),
        "  dy  = %+.2f ± %.2f px  (+ = SECONDARY sits lower)" % (dy, err[3]),
        "  ring centre = (%.2f ± %.2f, %.2f ± %.2f) px in PRIMARY coords"
        % (cx, err[0], cy, err[1]),
        "",
        "How circular is each ring (with the fitted offset applied)",
        "  %4s %9s %11s %8s %7s %8s %7s %12s   %9s %9s %7s"
        % ("ring", "R (px)", "points P/S", "covered", "RMS", "max dev", "RMS/R",
           "raw min/max", "roundness", "a-b (px)", "axis"),
    ]
    summary = []
    for k, r in enumerate(radii):
        sel = (ring == k) & keep
        if sel.sum() < 10:
            continue
        rk = res[sel]
        ex = fit_ellipse(X[sel], Y[sel], cx, cy, r)
        cov = coverage_deg(angles[sel])
        rms = float(np.sqrt(np.mean(rk ** 2)))
        raw = (r + rk.min()) / (r + rk.max())
        ellipse = (
            "%9.2f%% %9.2f %6.1f°" % (100.0 * ex[3] / ex[2], ex[2] - ex[3], ex[4])
            if cov >= MIN_ELLIPSE_ARC else "%27s" % "(arc too short)"
        )
        lines.append(
            "  %4d %9.2f %5d/%-5d %7.0f° %7.3f %8.3f %7.2f%% %12.2f%%   %s"
            % (
                k + 1, r,
                int((sel & (det == 0)).sum()), int((sel & (det == 1)).sum()),
                cov, rms, np.max(np.abs(rk)), 100.0 * rms / r, 100.0 * raw, ellipse,
            )
        )
        summary.append((k, r, ex))

    return FitResult(
        name=name,
        images=images,
        width=width,
        start_gap=start_gap,
        cx=float(cx), cy=float(cy), gap=float(gap), dy=float(dy), err=err,
        radii=list(radii),
        x=x, y=y, det=det, ring=ring, keep=keep, res=res,
        X=X, Y=Y, angles=angles,
        report="\n".join(lines),
        summary=summary,
    )


def make_figure(result):
    """The ring overlay and residual plot. Caller shows or saves it."""
    images = result.images
    width = result.width
    gap = result.gap
    dy = result.dy
    cx, cy = result.cx, result.cy
    radii = result.radii
    X, Y, keep = result.X, result.Y, result.keep
    angles, res, ring, det = result.angles, result.res, result.ring, result.det
    h = images[0].shape[0]
    fig = Figure(figsize=(12, 9))
    ax = fig.add_subplot(2, 1, 1)
    ax_res = fig.add_subplot(2, 1, 2)
    vmax = max(np.percentile(images[1], 99), 1)
    ax.imshow(images[0], cmap="hot", vmin=0, vmax=vmax,
              extent=(-0.5, width - 0.5, h - 0.5, -0.5))
    ax.imshow(images[1], cmap="hot", vmin=0, vmax=vmax,
              extent=(width + gap - 0.5, width + gap + images[1].shape[1] - 0.5,
                      h + dy - 0.5, dy - 0.5))
    ax.set_xlim(-0.5, width + gap + images[1].shape[1] - 0.5)
    ax.set_ylim(max(h, h + dy) - 0.5, min(0, dy) - 0.5)
    ax.set_facecolor("black")
    for r in radii:
        ax.add_patch(Circle((cx, cy), r, fill=False, edgecolor="lime", linewidth=0.8))
    ax.plot(X[keep], Y[keep], "o", color="cyan", markersize=1.5)
    ax.plot(cx, cy, "x", color="lime", markersize=10)
    ax.set_title("%s   gap = %.2f px, dy = %+.2f px" % (result.name, gap, dy))
    ax.set_xlabel("x (px)")
    ax.set_ylabel("y (px)")
    ax.set_aspect("equal")

    colours = plt.rcParams["axes.prop_cycle"].by_key()["color"]
    for k, r in enumerate(radii):
        label = "ring %d (R=%.0f)" % (k + 1, r)
        for d, marker in ((0, "o"), (1, "^")):
            sel = (ring == k) & keep & (det == d)
            if sel.any():
                ax_res.plot(angles[sel], res[sel], marker, color=colours[k % len(colours)],
                            markersize=2.5, linestyle="none", label=label)
                label = None
    ax_res.axhline(0, color="k", linewidth=0.8)
    ax_res.set_xlim(0, 360)
    span = max(1.0, 1.2 * np.max(np.abs(res[keep]))) if np.any(keep) else 1.0
    ax_res.set_ylim(-span, span)
    ax_res.set_xlabel("angle (deg, clockwise from +x on screen)   o = PRIMARY, ^ = SECONDARY")
    ax_res.set_ylabel("residual (px)")
    if radii:
        ax_res.legend(loc="upper right", fontsize=8, ncol=len(radii))
    fig.tight_layout()
    return fig


def _cli_args(argv):
    stamp = None
    gap = START_GAP
    show = True
    i = 0
    args = list(argv[1:])
    while i < len(args):
        item = args[i]
        if item == "--no-show":
            show = False
        elif item == "--gap" and i + 1 < len(args):
            gap = float(args[i + 1])
            i += 1
        elif item.startswith("--gap="):
            gap = float(item.split("=", 1)[1])
        elif not item.startswith("--") and stamp is None:
            stamp = item
        i += 1
    return stamp, gap, show


def main(argv=None):
    stamp, start_gap, show = _cli_args(sys.argv if argv is None else argv)
    primary_path, secondary_path = find_pair(desktop_dir(), stamp)
    images = [load_image(primary_path), load_image(secondary_path)]
    name = os.path.basename(primary_path).replace("_PRIMARY", "")
    print("%s  +  %s" % (os.path.basename(primary_path), os.path.basename(secondary_path)))
    result = run_fit(images, start_gap, name=name)
    print()
    print(result.report)
    fig = make_figure(result)
    out = os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        name.replace(".tiff", "_ringfit.png"),
    )
    fig.savefig(out, dpi=120)
    print("\nPlot saved to %s" % out)
    if show:
        plt.show()


if __name__ == "__main__":
    main()
