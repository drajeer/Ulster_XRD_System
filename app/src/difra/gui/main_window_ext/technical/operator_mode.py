"""Operator window flag.

Set by Start_Diffra_Operator.bat before the GUI starts. Diffra Live does not
set it, so a Live process keeps the current window, disk and moves.
"""

import os


def operator_mode():
    return os.environ.get("DIFRA_OPERATOR", "").strip().lower() in ("1", "true", "yes", "on")
