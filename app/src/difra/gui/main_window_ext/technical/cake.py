"""Cake (2D) integration: intensity against q and azimuth chi, one per detector.

Same geometry, bad-pixel mask, solid-angle correction and q bin width as the 1D I(q)
(agbh_20mm_poni._integrate_iq), with CAKE_AZIMUTH_BINS bins over -180..180 deg.
Bins no pixel falls into are NaN (a chip only covers part of the circle).
"""

import logging

import numpy as np

logger = logging.getLogger(__name__)

CAKE_AZIMUTH_BINS = 360  # 1 deg per bin


def integrate_cake(ai, image, mask=None, azimuth_bins=CAKE_AZIMUTH_BINS):
    """(q nm^-1, chi deg, intensity[chi, q]) or None when nothing can be integrated."""
    from difra.gui.main_window_ext.technical.agbh_20mm_poni import _chip_q_range, _q_edges

    data = np.asarray(image, dtype=np.float64)
    bad = ~np.isfinite(data)
    if mask is not None and np.shape(mask) == data.shape:
        bad |= np.asarray(mask, dtype=bool)
    data = np.where(bad, 0.0, data)
    q_range = _chip_q_range(ai, data.shape, bad)
    if q_range is None:
        return None
    npt, radial_range = _q_edges(*q_range)
    result = ai.integrate2d_ng(
        data,
        npt,
        int(azimuth_bins),
        unit="q_nm^-1",
        correctSolidAngle=True,
        radial_range=radial_range,
        azimuth_range=(-180.0, 180.0),
        mask=bad.astype(np.int8) if bad.any() else None,
    )
    q = np.asarray(result.radial, dtype=float)
    chi = np.asarray(result.azimuthal, dtype=float)
    intensity = np.array(result.intensity, dtype=float)
    count = getattr(result, "count", None)
    if count is not None and np.shape(count) == intensity.shape:
        intensity[np.asarray(count, dtype=float) <= 0] = np.nan
    else:
        intensity[intensity == 0] = np.nan
    return q, chi, intensity
