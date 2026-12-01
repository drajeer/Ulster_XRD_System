"""Diagnose 2 cm Auto PONI on the user TIFF."""
import numpy as np
from PIL import Image
from difra.gui.main_window_ext.technical import agbh_20mm_poni as m
from scipy.signal import find_peaks

path = r"C:\Users\mraje\OneDrive\Desktop\acq_20261024_195805_PRIMARY.tiff"
img = np.asarray(Image.open(path), dtype=np.float64)
cx, cy, box = m._beam_centre_max_kernel(img)
print("beam", cx, cy, box)

cal = m.get_calibrant("AgBh")
cal.wavelength = m.CU_WAVELENGTH_M
tth = np.asarray(cal.get_2th(), dtype=float)
print("expected radii at 20 mm:")
for i in range(6):
    r = 0.020 * np.tan(tth[i]) / m.PIXEL_M
    print(f"  ring {i+1}: {r:.1f} px")

# radial profile average over good angles
for ang in (45.0, 90.0, 135.0):
    xs, ys, radius, intensity = m._ray_profile(img, cx, cy, ang)
    smooth = np.convolve(intensity, np.ones(5) / 5.0, mode="same")
    found, _ = find_peaks(smooth, prominence=max(0.05 * np.ptp(smooth[radius >= 8]), 1.0), distance=6)
    found = found[radius[found] >= 8]
    print(f"ang={ang} peaks>8px={list(np.round(radius[found][:8], 1))}")
    for target in (9.6, 19.2, 28.8, 38.4, 48.0, 57.7):
        band = (radius >= target - 5) & (radius <= target + 5)
        if np.any(band):
            i = int(np.argmax(smooth[band]))
            print(f"  near {target:.0f}: r={radius[band][i]:.1f} I={smooth[band][i]:.1f}")

# try profiles
from dataclasses import replace

variants = [
    ("current", m.PROFILE_20MM),
    ("min8", replace(m.PROFILE_20MM, min_radius_px=8.0)),
    ("min8_sep8", replace(m.PROFILE_20MM, min_radius_px=8.0, min_peak_separation_px=8.0)),
    ("rings2345", replace(m.PROFILE_20MM, ring_orders=(2, 3, 4, 5), ring_indices=(1, 2, 3, 4), min_radius_px=15.0)),
    ("rings3456", replace(m.PROFILE_20MM, ring_orders=(3, 4, 5, 6), ring_indices=(2, 3, 4, 5), min_radius_px=20.0, n_peaks=4)),
]
for name, profile in variants:
    # bypass broken expected chooser: call fit with monkeypatch
    angles = np.linspace(profile.angle_lo_deg, profile.angle_hi_deg, profile.n_angles)
    rays = [m._analyse_ray(img, cx, cy, float(a), profile) for a in angles]
    usable = sum(1 for r in rays if m._ray_labels_ok(r, profile))
    print(f"\n{name}: usable {usable}/10  sample peaks={[list(np.round(r.peak_r,1)) for r in rays[:3]]}")
    try:
        _a, _b, _c, _d, geo, _p = m._fit_primary(img, profile)
        print(f"  FIT OK dist_mm={geo.dist*1e3:.2f}")
    except Exception as e:
        print(f"  FIT FAIL: {str(e).replace(chr(0x2265), '>=')}")
