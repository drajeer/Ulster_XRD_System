"""Extra arrays saved with each sample point, and the transmission map per sample.

Per point, next to the raw detector frames the container already holds:
  det_primary/bg_corrected_signal, det_secondary/bg_corrected_signal
      counts/s:  meas/t - BG/t x T   (technical BACKGROUND, T from the map)
  det_*/iq_raw/{q,intensity}, det_*/iq_bg_corrected/{q,intensity}
      1D I(q) with the container PONI, the same way the detector panel plots it
  det_*/cake_raw/{q,chi,intensity}, det_*/cake_bg_corrected/{q,chi,intensity}
      2D cake, intensity[chi, q], same PONI, mask and q bins; 1 deg chi bins (cake.py)
  combined_view/raw, combined_view/bg_corrected
      PRIMARY | gap (detector_gap_px) | SECONDARY, bad pixels NaN, as the detector panel shows it

Per sample, an analytical measurement (analysis_type "transmission_map") whose
det_primary/processed_signal is the T % map, with the ROI map and axes beside it.
"""

import logging
import os
from pathlib import Path

import h5py
import numpy as np

from difra.gui.main_window_ext.technical.bad_pixel_mask import (
    CHIP_PX,
    apply_display_nans,
    combine_gap_px,
    combined_bad_mask,
)
from difra.gui.main_window_ext.technical.map_stage import _combine_chips

logger = logging.getLogger(__name__)

BG_FORMULA = "meas/t - bg/t * T"


def split_chips(combined):
    """PRIMARY and SECONDARY from a PRIMARY | gap | SECONDARY image."""
    array = np.asarray(combined, dtype=float)
    primary = array[:, :CHIP_PX]
    start = CHIP_PX + combine_gap_px()
    secondary = array[:, start:start + CHIP_PX]
    return primary, secondary


def _alias_frames(all_data, poni_alias_map):
    frames = {}
    for alias, detector_id in (poni_alias_map or {}).items():
        name = str(alias).upper()
        if name in ("PRIMARY", "SECONDARY") and detector_id in all_data:
            frames[name] = np.asarray(all_data[detector_id], dtype=float)
    return frames


def _poni_text(owner, alias, distance_cm=None):
    """PONI text for alias; prefer the cache for this working distance when present."""
    alias_u = str(alias or "").upper()
    if distance_cm is None:
        distance_cm = _scattering_distance_cm(owner)
    by_dist = getattr(owner, "ponis_by_distance", None) or {}
    if distance_cm is not None and by_dist:
        block = None
        try:
            want = float(distance_cm)
        except (TypeError, ValueError):
            want = None
        if want is not None:
            block = by_dist.get(want) or by_dist.get(float(want))
            if block is None:
                for key, value in by_dist.items():
                    try:
                        if abs(float(key) - want) < 0.5:
                            block = value
                            break
                    except (TypeError, ValueError):
                        continue
        if isinstance(block, dict):
            for key, text in block.items():
                if alias_u in str(key).upper() and text:
                    return str(text)
    ponis = getattr(owner, "ponis", None) or {}
    for key, text in ponis.items():
        if alias_u in str(key).upper() and text:
            return str(text)
    return ""


def _scattering_distance_cm(owner):
    """Working distance for I(q) binning (2 cm vs 17 cm)."""
    from difra.gui.main_window_ext.technical.agbh_20mm_poni import _working_distance_cm

    try:
        return float(_working_distance_cm(owner))
    except Exception:
        raw = getattr(owner, "working_distance_cm", None)
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None


def _apply_iq_bin_width(owner, distance_cm=None):
    """Use setup iq_bin_width_by_distance_cm so 2 cm and 17 cm bin differently."""
    from difra.gui.main_window_ext.technical.agbh_20mm_poni import set_iq_bin_width

    if distance_cm is None:
        distance_cm = _scattering_distance_cm(owner)
    return set_iq_bin_width(getattr(owner, "config", None), distance_cm)


def _iq(owner, alias, image, distance_cm=None):
    from difra.gui.main_window_ext.technical.agbh_20mm_poni import (
        _ai_from_poni,
        _integrate_iq,
    )

    from difra.gui.main_window_ext.technical.bad_pixel_mask import chip_bad_mask

    if distance_cm is None:
        distance_cm = _scattering_distance_cm(owner)
    poni = _poni_text(owner, alias, distance_cm=distance_cm)
    if not poni:
        return None
    _apply_iq_bin_width(owner, distance_cm)
    # Bad pixels (and NaN) are left out of the average, not counted as zeros.
    q, intensity, _note = _integrate_iq(
        _ai_from_poni(poni), image, mask=chip_bad_mask(alias, getattr(owner, "config", None))
    )
    return np.asarray(q, dtype=float), np.asarray(intensity, dtype=float)


def q_axis_for_alias(owner, alias, distance_cm=None):
    """q bin centres (nm^-1) for a detector from its PONI, without taking a frame.

    Uses the working-distance bin width (0.05 nm^-1 at 2 cm, 0.01 nm^-1 at 17 cm
    on Xena2) and the currently loaded PONI geometry for that distance.
    """
    from difra.gui.main_window_ext.technical.agbh_20mm_poni import (
        _ai_from_poni,
        _chip_q_range,
        _q_edges,
    )
    from difra.gui.main_window_ext.technical.bad_pixel_mask import CHIP_PX, chip_bad_mask

    if distance_cm is None:
        distance_cm = _scattering_distance_cm(owner)
    poni = _poni_text(owner, alias, distance_cm=distance_cm)
    if not poni:
        return None
    width = _apply_iq_bin_width(owner, distance_cm)
    ai = _ai_from_poni(poni)
    shape = getattr(getattr(ai, "detector", None), "shape", None)
    if shape is None or len(shape) != 2:
        shape = (CHIP_PX, CHIP_PX)
    bad = chip_bad_mask(alias, getattr(owner, "config", None))
    q_range = _chip_q_range(ai, shape, bad)
    if q_range is None:
        return None
    npt, (low, high) = _q_edges(*q_range, width=width)
    edges = np.linspace(low, high, int(npt) + 1)
    return 0.5 * (edges[:-1] + edges[1:])


def scattering_live_path():
    """Default live file the standalone viewer watches."""
    return Path(r"C:\Users\mraje\Downloads\scattering_map_live.h5")


def write_scattering_map_file(path, panel, owner=None):
    """Write a self-contained scattering_map HDF5 for the standalone viewer."""
    primary = getattr(panel, "iq_primary", None)
    secondary = getattr(panel, "iq_secondary", None)
    q_primary = getattr(panel, "q_primary", None)
    q_secondary = getattr(panel, "q_secondary", None)
    if primary is None or secondary is None or panel.scan_xs is None or panel.scan_ys is None:
        return None
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    distance = getattr(panel, "scattering_distance_cm", None)
    if distance is None and owner is not None:
        distance = _scattering_distance_cm(owner)
    with h5py.File(str(tmp), "w") as handle:
        group = handle.require_group("scattering_map")
        _write(group, "iq_primary", np.asarray(primary, dtype=np.float32))
        _write(group, "iq_secondary", np.asarray(secondary, dtype=np.float32))
        if q_primary is not None:
            _write(group, "q_primary", np.asarray(q_primary, dtype=float), units="nm^-1")
        if q_secondary is not None:
            _write(group, "q_secondary", np.asarray(q_secondary, dtype=float), units="nm^-1")
        _write(group, "x_mm", np.asarray(panel.scan_xs, dtype=float), units="mm")
        _write(group, "y_mm", np.asarray(panel.scan_ys, dtype=float), units="mm")
        group.attrs["exposure_s"] = float(getattr(panel, "map_seconds", 0.0) or 0.0)
        group.attrs["beamstop"] = "out"
        if distance is not None:
            group.attrs["distance_cm"] = float(distance)
        group.attrs["layout"] = "iq_*[iy, ix, iq]; NaN where the cell was not measured"
    # Atomic replace so the standalone viewer never reads a half-written file.
    os.replace(str(tmp), str(path))
    return str(path)


def write_scattering_map(owner, panel):
    """Store PRIMARY/SECONDARY I(q) cubes as an analytical measurement. GUI thread."""
    # Always refresh the live file for the standalone viewer.
    try:
        write_scattering_map_file(scattering_live_path(), panel, owner=owner)
    except Exception:
        logger.warning("Could not write scattering_map_live.h5", exc_info=True)
    manager = getattr(owner, "session_manager", None)
    if manager is None or not manager.is_session_active():
        return None
    primary = getattr(panel, "iq_primary", None)
    secondary = getattr(panel, "iq_secondary", None)
    q_primary = getattr(panel, "q_primary", None)
    q_secondary = getattr(panel, "q_secondary", None)
    if primary is None or secondary is None or panel.scan_xs is None or panel.scan_ys is None:
        return None
    detector_id = "PRIMARY"
    for det in (getattr(owner, "config", None) or {}).get("detectors", []):
        if str(det.get("alias", "")).upper() == "PRIMARY":
            detector_id = det.get("id", "PRIMARY")
            break
    # Placeholder 2D signal so the analytical measurement API has a PRIMARY array.
    slice0 = np.asarray(primary[:, :, 0] if primary.ndim == 3 else primary, dtype=np.float32)
    schema = manager.schema
    ana_path = manager.writer.add_analytical_measurement(
        file_path=manager.session_path,
        measurement_data={detector_id: slice0},
        detector_metadata={detector_id: {"integration_time_ms": 1000.0 * float(panel.map_seconds or 0.0)}},
        poni_alias_map={"PRIMARY": detector_id},
        analysis_type="scattering_map",
        analysis_role=getattr(schema, "ANALYSIS_ROLE_UNSPECIFIED", "unspecified"),
        raw_files=None,
    )
    with h5py.File(manager.session_path, "a") as handle:
        group = handle[ana_path].require_group("scattering_map")
        _write(group, "iq_primary", np.asarray(primary, dtype=np.float32))
        _write(group, "iq_secondary", np.asarray(secondary, dtype=np.float32))
        if q_primary is not None:
            _write(group, "q_primary", np.asarray(q_primary, dtype=float), units="nm^-1")
        if q_secondary is not None:
            _write(group, "q_secondary", np.asarray(q_secondary, dtype=float), units="nm^-1")
        _write(group, "x_mm", np.asarray(panel.scan_xs, dtype=float), units="mm")
        _write(group, "y_mm", np.asarray(panel.scan_ys, dtype=float), units="mm")
        group.attrs["exposure_s"] = float(panel.map_seconds or 0.0)
        group.attrs["beamstop"] = "out"
        distance = getattr(panel, "scattering_distance_cm", None)
        if distance is None:
            distance = _scattering_distance_cm(owner)
        if distance is not None:
            group.attrs["distance_cm"] = float(distance)
        group.attrs["layout"] = "iq_*[iy, ix, iq]; NaN where the cell was not measured"
    return ana_path


def _cake(owner, alias, image):
    from difra.gui.main_window_ext.technical.agbh_20mm_poni import _ai_from_poni
    from difra.gui.main_window_ext.technical.bad_pixel_mask import chip_bad_mask
    from difra.gui.main_window_ext.technical.cake import integrate_cake

    poni = _poni_text(owner, alias)
    if not poni:
        return None
    return integrate_cake(_ai_from_poni(poni), image, mask=chip_bad_mask(alias, getattr(owner, "config", None)))


def _write_cake(group, name, cake):
    if cake is None:
        return
    if name in group:
        del group[name]
    sub = group.create_group(name)
    sub.attrs["layout"] = "intensity[chi, q]; NaN where no pixel falls in the bin"
    _write(sub, "q", cake[0], units="nm^-1")
    _write(sub, "chi", cake[1], units="deg")
    _write(sub, "intensity", np.asarray(cake[2], dtype=np.float32))


def _write(group, name, data, **attrs):
    if name in group:
        del group[name]
    dataset = group.create_dataset(name, data=data, compression="gzip", compression_opts=4)
    for key, value in attrs.items():
        dataset.attrs[key] = value
    return dataset


def _write_iq(group, name, iq):
    if iq is None:
        return
    if name in group:
        del group[name]
    sub = group.create_group(name)
    _write(sub, "q", iq[0], units="nm^-1")
    _write(sub, "intensity", iq[1])


def write_point_extras(owner, session_path, measurement_path, all_data, poni_alias_map,
                       x_mm, y_mm, seconds, transmission):
    """Add BG-corrected frames, 1D plots and the combined view to one point. GUI thread."""
    frames = _alias_frames(all_data, poni_alias_map)
    if "PRIMARY" not in frames or "SECONDARY" not in frames:
        logger.warning("Point extras skipped: need PRIMARY and SECONDARY frames")
        return False
    seconds = max(float(seconds or 0.0), 1e-6)
    from difra.gui.main_window_ext.technical.map_background import active_background

    # Map background (default) or the technical BACKGROUND; scale by T_point / T_bg-spot.
    bg, t_bg, bg_label = active_background(owner)
    point_t = 1.0 if transmission is None else float(transmission)
    use_t = point_t / t_bg

    raw = {alias: frames[alias] for alias in ("PRIMARY", "SECONDARY")}
    corrected = None
    if bg is not None:
        bg_primary, bg_secondary = split_chips(bg)
        corrected = {
            "PRIMARY": raw["PRIMARY"] / seconds - bg_primary * use_t,
            "SECONDARY": raw["SECONDARY"] / seconds - bg_secondary * use_t,
        }

    bad = combined_bad_mask(getattr(owner, "config", None))
    combined_raw = apply_display_nans(_combine_chips(raw["PRIMARY"], raw["SECONDARY"]), bad)
    combined_corr = None
    if corrected is not None:
        combined_corr = apply_display_nans(
            _combine_chips(corrected["PRIMARY"], corrected["SECONDARY"]), bad
        )

    with h5py.File(session_path, "a") as handle:
        meas = handle[measurement_path]
        for alias, role in (("PRIMARY", "det_primary"), ("SECONDARY", "det_secondary")):
            det = meas.require_group(role)
            shown_raw, shown_corr = split_chips(combined_raw)[0 if alias == "PRIMARY" else 1], None
            if combined_corr is not None:
                shown_corr = split_chips(combined_corr)[0 if alias == "PRIMARY" else 1]
            if corrected is not None:
                _write(
                    det, "bg_corrected_signal", corrected[alias].astype(np.float32),
                    units="counts/s", formula=BG_FORMULA, transmission=use_t,
                    exposure_s=seconds,
                )
            try:
                _write_iq(det, "iq_raw", _iq(owner, alias, shown_raw))
                if shown_corr is not None:
                    _write_iq(det, "iq_bg_corrected", _iq(owner, alias, shown_corr))
            except Exception:
                logger.warning("1D integration failed for %s", alias, exc_info=True)
            try:
                _write_cake(det, "cake_raw", _cake(owner, alias, shown_raw))
                if shown_corr is not None:
                    _write_cake(det, "cake_bg_corrected", _cake(owner, alias, shown_corr))
            except Exception:
                logger.warning("Cake integration failed for %s", alias, exc_info=True)
        view = meas.require_group("combined_view")
        view.attrs["layout"] = "PRIMARY | %d px gap | SECONDARY; bad pixels NaN" % combine_gap_px()
        _write(view, "raw", combined_raw.astype(np.float32), units="counts")
        if combined_corr is not None:
            _write(view, "bg_corrected", combined_corr.astype(np.float32),
                   units="counts/s", formula=BG_FORMULA, transmission=use_t)
        meas.attrs["stage_x_mm"] = float(x_mm)
        meas.attrs["stage_y_mm"] = float(y_mm)
        meas.attrs["transmission_used"] = use_t
        meas.attrs["transmission_point"] = point_t
        meas.attrs["transmission_background_spot"] = t_bg
        meas.attrs["background_source"] = bg_label or "none"
    return True


def write_transmission_map_file(path, panel, owner=None):
    """Write a self-contained transmission_map HDF5 (T %, ROI, axes)."""
    if panel.roi is None or panel.scan_xs is None or panel.scan_ys is None:
        return None
    rebuild = getattr(panel, "_rebuild_transmission", None)
    if callable(rebuild):
        rebuild()
    trans = panel.transmission if panel.transmission is not None else np.full_like(panel.roi, np.nan)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with h5py.File(str(tmp), "w") as handle:
        group = handle.require_group("transmission_map")
        _write(group, "transmission_percent", np.asarray(trans, dtype=np.float32), units="%")
        _write(group, "roi_sum", np.asarray(panel.roi, dtype=np.float32), units="counts")
        _write(group, "x_mm", np.asarray(panel.scan_xs, dtype=float), units="mm")
        _write(group, "y_mm", np.asarray(panel.scan_ys, dtype=float), units="mm")
        group.attrs["exposure_s"] = float(getattr(panel, "map_seconds", 0.0) or 0.0)
        group.attrs["layout"] = "transmission_percent[iy, ix]; NaN where the cell was not measured"
        i0 = None
        getter = getattr(panel, "_background_value", None)
        if callable(getter):
            try:
                i0 = getter()
            except Exception:
                i0 = None
        group.attrs["i0_roi_sum"] = float(i0) if i0 is not None else np.nan
        if getattr(panel, "bg_iy", None) is not None and getattr(panel, "bg_ix", None) is not None:
            group.attrs["i0_x_mm"] = float(panel.scan_xs[panel.bg_ix])
            group.attrs["i0_y_mm"] = float(panel.scan_ys[panel.bg_iy])
        group.attrs["i0_mode"] = "manual" if getattr(panel, "i0_manual", False) else "auto max 3x3 centre"
        group.attrs["formula"] = "T% = 100 * roi / roi[I0 cell]"
    os.replace(str(tmp), str(path))
    return str(path)


def write_transmission_map(owner, panel):
    """Store the sample's transmission map as an analytical measurement. GUI thread."""
    manager = getattr(owner, "session_manager", None)
    if manager is None or not manager.is_session_active():
        return None
    if panel.roi is None or panel.scan_xs is None:
        return None
    panel._rebuild_transmission()
    trans = panel.transmission if panel.transmission is not None else np.full_like(panel.roi, np.nan)
    detector_id = "PRIMARY"
    for det in (getattr(owner, "config", None) or {}).get("detectors", []):
        if str(det.get("alias", "")).upper() == "PRIMARY":
            detector_id = det.get("id", "PRIMARY")
    schema = manager.schema
    ana_path = manager.writer.add_analytical_measurement(
        file_path=manager.session_path,
        measurement_data={detector_id: np.asarray(trans, dtype=np.float32)},
        detector_metadata={detector_id: {"integration_time_ms": 1000.0 * float(panel.map_seconds or 0.0)}},
        poni_alias_map={"PRIMARY": detector_id},
        analysis_type="transmission_map",
        analysis_role=getattr(schema, "ANALYSIS_ROLE_UNSPECIFIED", "unspecified"),
        raw_files=None,
    )
    with h5py.File(manager.session_path, "a") as handle:
        group = handle[ana_path].require_group("transmission_map")
        _write(group, "transmission_percent", np.asarray(trans, dtype=np.float32), units="%")
        _write(group, "roi_sum", np.asarray(panel.roi, dtype=np.float32), units="counts")
        _write(group, "x_mm", np.asarray(panel.scan_xs, dtype=float), units="mm")
        _write(group, "y_mm", np.asarray(panel.scan_ys, dtype=float), units="mm")
        i0 = panel._background_value()
        group.attrs["i0_roi_sum"] = float(i0) if i0 is not None else np.nan
        using_bg = bool(getattr(panel, "_using_bg_i0", lambda: False)())
        if using_bg:
            bg = panel.i0_bg
            group.attrs["i0_mode"] = "background, beamstop in"
            group.attrs["i0_rate_counts_per_s"] = float(bg["rate"])
            group.attrs["i0_measure_s"] = float(bg["seconds"])
            group.attrs["i0_frames"] = int(bg["frames"])
            group.attrs["i0_measured_at"] = str(bg["time"])
            group.attrs["i0_x_mm"] = float(bg["x_mm"])
            group.attrs["i0_y_mm"] = float(bg["y_mm"])
            group.attrs["formula"] = "T% = 100 * (roi / exposure_s) / i0_rate_counts_per_s"
        else:
            group.attrs["i0_mode"] = "manual" if panel.i0_manual else "auto max 3x3 centre"
            if panel.bg_iy is not None and panel.bg_ix is not None:
                group.attrs["i0_x_mm"] = float(panel.scan_xs[panel.bg_ix])
                group.attrs["i0_y_mm"] = float(panel.scan_ys[panel.bg_iy])
            group.attrs["formula"] = "T% = 100 * roi / roi[I0 cell]"
        group.attrs["exposure_s"] = float(panel.map_seconds or 0.0)
        i0_bg = getattr(panel, "i0_bg", None)
        if i0_bg:
            # The Background I0 (beamstop in), stored whether or not T used it.
            i0_group = group.require_group("i0_background")
            if i0_bg.get("rate_image") is not None:
                _write(i0_group, "rate_image", np.asarray(i0_bg["rate_image"], dtype=np.float32), units="counts/s")
            i0_group.attrs["roi_rate_counts_per_s"] = float(i0_bg["rate"])
            for key in ("roi_sum", "seconds", "frames", "frame_s", "x_mm", "y_mm"):
                if i0_bg.get(key) is not None:
                    i0_group.attrs[key] = float(i0_bg[key])
            i0_group.attrs["time"] = str(i0_bg.get("time", ""))
            i0_group.attrs["position"] = str(i0_bg.get("label", ""))
            i0_group.attrs["beamstop"] = "in"
            i0_group.attrs["used_for_t"] = bool(using_bg)
        map_bg = getattr(panel, "map_bg", None)
        if map_bg and map_bg.get("rate") is not None:
            # This sample's background, collected at the map's I0 cell (beamstop out).
            bg_group = group.require_group("map_background")
            _write(bg_group, "rate", np.asarray(map_bg["rate"], dtype=np.float32), units="counts/s")
            for key in ("seconds", "frames", "frame_s", "x_mm", "y_mm"):
                bg_group.attrs[key] = float(map_bg[key])
            bg_group.attrs["t_fraction_at_spot"] = float(map_bg["t_fraction"]) if map_bg.get("t_fraction") else np.nan
            bg_group.attrs["time"] = str(map_bg["time"])
            bg_group.attrs["beamstop"] = "out"
        if panel.sides:
            for key, value in panel.sides.items():
                if key == "clipped":
                    # Straight stage-limit edges: {"bottom": True, ...} — not numeric.
                    clipped = value if isinstance(value, dict) else {}
                    for name, flag in clipped.items():
                        if flag:
                            group.attrs["sides_clipped_" + str(name)] = True
                    continue
                try:
                    group.attrs["sides_" + key] = float(value)
                except (TypeError, ValueError):
                    continue
        group.attrs["t_definition"] = "transmission_percent: 100 * ROI / ROI at this sample's I0 cell"
        technical = dict(getattr(panel, "technical_i0", None) or {})
        if technical:
            tech = group.require_group("technical_i0")
            tech.attrs["description"] = "ROI counts/s with the beamstop in, at the Background centre, per technical position"
            for kind, values in technical.items():
                sub = tech.require_group(kind)
                for key, value in (values or {}).items():
                    if isinstance(value, (int, float)):
                        sub.attrs[key] = float(value)
                    elif isinstance(value, str):
                        sub.attrs[key] = value
        points = list(getattr(owner, "transmission_scan_points", None) or [])
        if points:
            _write(group, "chosen_points_xy_t", np.array(
                [[p["x"], p["y"], p.get("t", np.nan), p.get("target", np.nan)] for p in points],
                dtype=float,
            ), columns="x_mm, y_mm, T%, target T%")
    return ana_path
