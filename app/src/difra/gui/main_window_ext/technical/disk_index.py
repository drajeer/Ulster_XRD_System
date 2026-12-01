"""Saved disks: a disk ID, a small index file per disk, and tags in each session container.

Nothing is copied. Each sample's data stays in its own session container; the
container gets attributes on /entry/sample (disk_id, disk_position, disk_sample)
and the index file lists, per sample, where that container is.

Index: <data folder>/disks/<disk_id>.json
"""

import json
import logging
import re
import time
from pathlib import Path

logger = logging.getLogger(__name__)

DEFAULT_DATA_ROOT = Path(r"C:\Users\Public\Documents\Diffra\Ulster_Copper_2")


def data_root(config):
    base = (config or {}).get("difra_base_folder") if isinstance(config, dict) else None
    return Path(base) if base else DEFAULT_DATA_ROOT


def disks_folder(config):
    folder = data_root(config) / "disks"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def stamp():
    return time.strftime("%Y%m%d_%H%M")


def default_disk_id():
    return "Disk_%s" % stamp()


def disk_id_from_name(text, default):
    """Empty stays the timestamp id; a typed name is added after it."""
    text = str(text or "").strip()
    if not text or text == default:
        return default
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", text).strip("_")
    if not safe:
        return default
    return "%s_%s" % (default, safe)


def index_path(config, disk_id):
    return disks_folder(config) / ("%s.json" % disk_id)


def load_index(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        logger.warning("Could not read disk index %s", path, exc_info=True)
        return None


def save_index(path, index):
    path = Path(path)
    index["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(index, indent=2), encoding="utf-8")
    tmp.replace(path)


def _norm_distance_key(cm):
    """Stable JSON key for a working distance ('2' or '17')."""
    try:
        value = float(cm)
    except (TypeError, ValueError):
        return str(cm)
    if abs(value - 2.0) < 0.5:
        return "2"
    if abs(value - 17.0) < 1.0:
        return "17"
    return "%g" % value


def distances_in_index(index):
    """Working distances present on this disk (floats), oldest/primary first."""
    if not isinstance(index, dict):
        return []
    raw = index.get("distances_cm")
    out = []
    if isinstance(raw, (list, tuple)):
        for item in raw:
            try:
                out.append(float(item))
            except (TypeError, ValueError):
                continue
    if out:
        return out
    by_dist = index.get("by_distance_cm")
    if isinstance(by_dist, dict) and by_dist:
        keys = []
        for key in by_dist:
            try:
                keys.append(float(key))
            except (TypeError, ValueError):
                continue
        return sorted(keys)
    try:
        return [float(index.get("distance_cm"))]
    except (TypeError, ValueError):
        return []


def distance_slice(index, distance_cm):
    """Per-distance block (technical_container, samples, …). Creates it if missing."""
    key = _norm_distance_key(distance_cm)
    by_dist = index.setdefault("by_distance_cm", {})
    if not isinstance(by_dist, dict):
        by_dist = {}
        index["by_distance_cm"] = by_dist
    block = by_dist.get(key)
    if not isinstance(block, dict):
        block = {
            "distance_cm": float(distance_cm) if distance_cm is not None else None,
            "technical_container": None,
            "samples": {},
        }
        # Seed from legacy top-level fields when this is the primary distance.
        try:
            primary = float(index.get("distance_cm"))
        except (TypeError, ValueError):
            primary = None
        if primary is not None and abs(primary - float(distance_cm)) < 0.5:
            if index.get("technical_container"):
                block["technical_container"] = index.get("technical_container")
            if index.get("technical_i0"):
                block["technical_i0"] = index.get("technical_i0")
            if index.get("samples"):
                block["samples"] = dict(index.get("samples") or {})
        by_dist[key] = block
    return block


def new_index(config, disk_id, name, distance_cm, distances_cm=None):
    path = index_path(config, disk_id)
    distances = []
    if distances_cm is not None:
        for item in distances_cm:
            try:
                distances.append(float(item))
            except (TypeError, ValueError):
                continue
    if not distances:
        try:
            distances = [float(distance_cm)]
        except (TypeError, ValueError):
            distances = [2.0]
    primary = distances[0]
    index = {
        "disk_id": disk_id,
        "name": name,
        "created": time.strftime("%Y-%m-%d %H:%M:%S"),
        "distance_cm": primary,
        "distances_cm": distances,
        "technical_container": None,
        "samples": {},
        "by_distance_cm": {},
    }
    for cm in distances:
        distance_slice(index, cm)
    save_index(path, index)
    return path, index


def sample_record(index, n, distance_cm=None):
    """Sample n's record for distance_cm (or primary top-level samples)."""
    if distance_cm is None:
        samples = index.setdefault("samples", {})
    else:
        samples = distance_slice(index, distance_cm).setdefault("samples", {})
    return samples.setdefault(str(n), {})


def find_session(config, record, distance_cm=None):
    """Where a sample's session container is now (it moves when archived).

    If record has by_distance sessions and distance_cm is set, prefer that slice.
    """
    if distance_cm is not None and isinstance(record, dict):
        by_dist = record.get("by_distance_cm") or record.get("sessions_by_distance_cm")
        if isinstance(by_dist, dict):
            sub = by_dist.get(_norm_distance_key(distance_cm))
            if isinstance(sub, dict):
                record = sub
    path = Path(str(record.get("path") or ""))
    name = record.get("session_file")
    # A Both scan used to leave the 2 cm archive path on the 17 cm record.
    # Only trust path when it is the session this record names.
    if path.is_file() and (not name or path.name == str(name)):
        return path
    if not name:
        return None
    root = data_root(config)
    for folder in (root / "archive" / "measurements", root / "measurements"):
        if folder.is_dir():
            for hit in folder.rglob(name):
                return hit
    return None


def list_disks(config):
    """Index files, newest first."""
    folder = disks_folder(config)
    return sorted(folder.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)


def json_safe(params):
    """The plain (JSON-storable) values of a dict; anything else is left out."""
    safe = {}
    for key, value in dict(params or {}).items():
        try:
            json.dumps(value)
        except (TypeError, ValueError):
            continue
        safe[str(key)] = value
    return safe


def replace_with_redo(path, n, new_fields):
    """Sample n's current scan becomes a "bad scan" in its history; the redo becomes current.

    Nothing is deleted or changed in any session container: the old one stays where it is.
    Returns the updated index.
    """
    index = load_index(path)
    if index is None:
        raise RuntimeError("Could not read the disk index %s" % path)
    samples = index.setdefault("samples", {})
    record = dict(samples.get(str(n)) or {})
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    history = list(record.get("history") or [])
    if record.get("session_file") or record.get("path"):
        history.append({
            "session_file": record.get("session_file"),
            "path": record.get("path"),
            "status": "bad scan",
            "was": record.get("status"),
            "marked_bad": now,
            "replaced_by": new_fields.get("session_file"),
        })
    record.update(new_fields)
    # Status stays as the caller sets it (usually "measuring"); "done" is set when
    # point measurements finish. Forcing done here made Repeat show 0 samples when a
    # later pass stopped mid-map and overwrote the label.
    record["redone"] = now
    record["history"] = history
    samples[str(n)] = record
    save_index(path, index)
    return index


def add_history(path, n, entry):
    """Add one entry to sample n's history (the current scan is not changed)."""
    index = load_index(path)
    if index is None:
        raise RuntimeError("Could not read the disk index %s" % path)
    record = index.setdefault("samples", {}).setdefault(str(n), {})
    entry = dict(entry)
    entry.setdefault("marked_bad", time.strftime("%Y-%m-%d %H:%M:%S"))
    record.setdefault("history", []).append(entry)
    save_index(path, index)
    return index


def tag_session(session_path, disk_id, position, sample, distance_cm=None):
    """Write the disk tag into an open (unlocked) session container."""
    import h5py

    with h5py.File(str(session_path), "a") as handle:
        group = handle.require_group("entry/sample")
        group.attrs["disk_id"] = str(disk_id)
        group.attrs["disk_position"] = int(position)
        group.attrs["disk_sample"] = str(sample)
        if distance_cm is not None:
            try:
                group.attrs["distance_cm"] = float(distance_cm)
            except (TypeError, ValueError):
                pass
