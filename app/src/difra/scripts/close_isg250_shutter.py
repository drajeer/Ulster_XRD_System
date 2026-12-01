"""Best-effort: close ISG250 shutter (Port A only). Used after Diffra exits/crashes.

Same Port A protocol as isg250_shutter.py / IuS_Control.
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

BIT_SHUTTER_CMD = 0x08
OUT_MASK = 0x1C
BITBANG_MODE = 0x04


def _ensure_ftd2xx():
    try:
        import ftd2xx

        return ftd2xx
    except ImportError:
        pass
    roots = []
    env_root = os.environ.get("DIFFRA_INSTALL_ROOT")
    if env_root:
        roots.append(Path(env_root) / "runtime-packages")
    roots.append(Path(r"C:\ProgramData\Diffra\Ulster_Copper_2\runtime-packages"))
    for root in roots:
        if root.is_dir():
            path = str(root)
            if path not in sys.path:
                sys.path.insert(0, path)
            try:
                import ftd2xx

                return ftd2xx
            except ImportError:
                continue
    raise ImportError("ftd2xx not available")


def main() -> int:
    try:
        ftd2xx = _ensure_ftd2xx()
        a = ftd2xx.openEx(b"ISG-250 A", 2)
    except Exception as exc:
        print("[WARN] ISG250 shutter close skipped: %s" % exc)
        return 0
    try:
        a.setBitMode(0x00, 0x00)
        a.setBitMode(OUT_MASK, BITBANG_MODE)
        a.purge()
        state = int(a.getBitMode())
        out = state & ~BIT_SHUTTER_CMD & 0xFF
        a.write(bytes([out]))
        time.sleep(0.05)
        try:
            a.purge(1)
        except Exception:
            a.purge()
        print("[OK] ISG250 shutter close commanded (0x%02X)" % out)
        return 0
    except Exception as exc:
        print("[WARN] ISG250 shutter close failed: %s" % exc)
        return 0
    finally:
        try:
            a.setBitMode(0x00, 0x00)
        except Exception:
            pass
        try:
            a.close()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
