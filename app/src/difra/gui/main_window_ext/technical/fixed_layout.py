"""Keep the main window's layout fixed while text changes.

A QLabel's minimum width is, by default, the width of its whole text. Labels whose text
changes all the time (detector note and stats, acquire status, map status, badges, stage
position…) then push the splitter between the detector and map panels, or widen the
window, every time a longer message appears.

pin_labels() gives every label an explicit minimum size of 1 px. A label still shows
its full text when there is room (its size hint is unchanged); a longer message is clipped
instead of moving anything else. The full text of a clipped label is in its tooltip.
"""

import logging

from difra.gui.qt_compat import QLabel, QObject, QEvent, QTimer

logger = logging.getLogger(__name__)


class _TooltipSync(QObject):
    """Tooltip = text for pinned labels without their own tooltip, so clipped text can be read."""

    def eventFilter(self, obj, event):
        if event.type() == QEvent.ToolTip and isinstance(obj, QLabel) and not obj.property("_own_tooltip"):
            text = obj.text()
            obj.setToolTip(text if obj.width() < obj.sizeHint().width() else "")
        return False


_SYNC = None


def pin_labels(root):
    """Pin every QLabel under root (see module doc). Safe to call again for new labels."""
    global _SYNC
    if _SYNC is None:
        _SYNC = _TooltipSync()
    count = 0
    for label in root.findChildren(QLabel):
        if label.property("_pinned"):
            continue
        label.setProperty("_pinned", True)
        label.setProperty("_own_tooltip", bool(label.toolTip()))
        # Both directions: an image put in a label later (camera, photos) must not grow the window either.
        label.setMinimumSize(max(1, label.minimumWidth()), max(1, label.minimumHeight()))
        label.installEventFilter(_SYNC)
        count += 1
    return count


def keep_pinned(root, delays_ms=(0, 2000, 10000)):
    """Pin now and again shortly after start-up, for panels that build their labels later."""

    def run():
        try:
            n = pin_labels(root)
            if n:
                logger.debug("Fixed layout: pinned %d label(s)", n)
        except Exception:
            logger.warning("Fixed layout: pinning labels failed", exc_info=True)

    for delay in delays_ms:
        QTimer.singleShot(int(delay), run)
