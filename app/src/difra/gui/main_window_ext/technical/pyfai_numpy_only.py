"""Make pyFAI use numpy instead of numexpr inside Diffra.

On this PC numexpr's MKL vector maths (mkl_vml_avx2) crashes the whole process
(access violation) when pyFAI builds an integrator's geometry, e.g. in
pyFAI.units ne_equation <- geometry.center_array <- integrate1d. pyFAI has a
numpy path for every numexpr use, taken when its module-level ``numexpr`` is
None, so this switches it off for pyFAI only. Results are the same; numexpr
stays installed for anything else.
"""

import logging
import sys

logger = logging.getLogger(__name__)
_done = False


def use_numpy_in_pyfai():
    global _done
    if _done:
        return True
    try:
        import pyFAI.units as units
        import pyFAI.geometry.core  # noqa: F401  (load it so it is patched too)
    except Exception:
        logger.debug("pyFAI not available; nothing to change", exc_info=True)
        return False
    for name, module in list(sys.modules.items()):
        if name.startswith("pyFAI") and module is not None and getattr(module, "numexpr", None) is not None:
            setattr(module, "numexpr", None)
    seen = set()
    for table_name in ("RADIAL_UNITS", "AZIMUTHAL_UNITS", "ANY_UNITS", "ANY_FIBER_UNITS"):
        for unit in (getattr(units, table_name, None) or {}).values():
            if id(unit) in seen:
                continue
            seen.add(id(unit))
            numpy_equation = getattr(unit, "_equation_np", None)
            if getattr(unit, "_equation_ne", None) is not None and numpy_equation is not None:
                unit._equation_ne = None
                unit.equation = numpy_equation
    _done = True
    logger.info("pyFAI set to numpy geometry (numexpr/MKL VML off for pyFAI)")
    return True
