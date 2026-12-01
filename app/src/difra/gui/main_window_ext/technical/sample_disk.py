"""The sample disk under the rotation Home button.

28 places at 360/28 degrees. Place 0 is Background, place 1 is AgBh, places
2-27 are Sample 1-26. Empty is not a place; it sits halfway between
Background and AgBh.
"""

import math

from difra.gui.qt_compat import Qt, QPointF, QRectF
from difra.gui.qt_compat import QBrush, QColor, QFont, QPainter, QPen
from difra.gui.qt_compat import QWidget

# Not a disk place. Empty is drawn and visited halfway between Background and AgBh.
EMPTY_INDEX = -1
SAMPLE_COUNT = 28
SAMPLE_STEP_DEG = 360.0 / 28.0


def empty_angle_deg():
    """Degrees from home to Empty: halfway from Background to AgBh."""
    return SAMPLE_STEP_DEG / 2.0


def sample_name(index):
    if index == EMPTY_INDEX:
        return "Empty"
    if index == 0:
        return "Background"
    if index == 1:
        return "AgBh"
    return "Sample %d" % (index - 1)


def sample_short(index):
    if index == EMPTY_INDEX:
        return "E"
    if index == 0:
        return "B"
    if index == 1:
        return "A"
    return str(index - 1)


class SampleDiskWidget(QWidget):
    """Disk of 28 places; a position is pressable once it has an image."""

    def __init__(self, on_pick, parent=None):
        super().__init__(parent)
        self._on_pick = on_pick
        self.available = [False] * SAMPLE_COUNT
        # True: every position can be clicked (the map panel turns any of them to the detector).
        self.pick_any = False
        self.selected = None
        self.position_deg = None
        self.detector_offset_deg = None
        self.setFixedSize(168, 168)
        self.setMouseTracking(True)

    def set_available(self, flags):
        self.available = [bool(flag) for flag in flags]
        self.update()

    def set_position(self, degrees):
        if degrees != self.position_deg:
            self.position_deg = degrees
            self.update()

    def _geometry(self):
        size = min(self.width(), self.height())
        center = QPointF(self.width() / 2.0, self.height() / 2.0)
        dot = 7.0
        ring = size / 2.0 - dot - 2.0
        return center, ring, dot

    def _dot_center(self, index):
        center, ring, _dot = self._geometry()
        # Home at the top, positive rotation drawn clockwise.
        theta = math.radians(index * SAMPLE_STEP_DEG - 90.0)
        return QPointF(center.x() + ring * math.cos(theta), center.y() + ring * math.sin(theta))

    def _empty_center(self):
        """Empty, inward of the ring, halfway from Background to AgBh."""
        center, ring, dot = self._geometry()
        theta = math.radians(empty_angle_deg() - 90.0)
        inner = ring - dot - 8.0
        return QPointF(center.x() + inner * math.cos(theta), center.y() + inner * math.sin(theta))

    def _on_empty_step(self, step):
        return abs((step % SAMPLE_COUNT) - 0.5) < 0.08

    def _index_at(self, point):
        _center, _ring, dot = self._geometry()
        spot = self._empty_center()
        hit = dot * 0.7 + 1.0
        if (spot.x() - point.x()) ** 2 + (spot.y() - point.y()) ** 2 <= hit ** 2:
            return EMPTY_INDEX
        for index in range(SAMPLE_COUNT):
            spot = self._dot_center(index)
            if (spot.x() - point.x()) ** 2 + (spot.y() - point.y()) ** 2 <= (dot + 1.0) ** 2:
                return index
        return None

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        center, ring, dot = self._geometry()
        palette = self.palette()
        text_color = palette.windowText().color()
        painter.setPen(QPen(QColor(128, 128, 128), 1))
        painter.setBrush(Qt.NoBrush)
        painter.drawEllipse(center, ring + dot + 1.0, ring + dot + 1.0)
        painter.drawEllipse(center, ring - dot - 1.0, ring - dot - 1.0)

        current = None
        at_empty = False
        if self.position_deg is not None:
            step = (self.position_deg % 360.0) / SAMPLE_STEP_DEG
            if self._on_empty_step(step):
                at_empty = True
            elif abs(step - round(step)) < 0.05:
                current = int(round(step)) % SAMPLE_COUNT
        at_detector = None
        at_detector_empty = False
        if self.position_deg is not None and self.detector_offset_deg is not None:
            step = ((self.position_deg - self.detector_offset_deg) % 360.0) / SAMPLE_STEP_DEG
            if self._on_empty_step(step):
                at_detector_empty = True
            elif abs(step - round(step)) < 0.05:
                at_detector = int(round(step)) % SAMPLE_COUNT

        font = QFont(self.font())
        font.setPixelSize(7)
        painter.setFont(font)
        for index in range(SAMPLE_COUNT):
            spot = self._dot_center(index)
            if self.available[index]:
                fill = QColor(46, 125, 200) if index >= 2 else QColor(200, 120, 40)
                ink = QColor(255, 255, 255)
            else:
                fill = QColor(200, 200, 200, 90)
                ink = QColor(140, 140, 140)
            painter.setPen(QPen(QColor(110, 110, 110), 1))
            painter.setBrush(QBrush(fill))
            painter.drawEllipse(spot, dot, dot)
            painter.setPen(ink)
            painter.drawText(
                QRectF(spot.x() - dot, spot.y() - dot, 2 * dot, 2 * dot),
                Qt.AlignCenter,
                sample_short(index),
            )
            if index == current:
                painter.setPen(QPen(QColor(220, 40, 40), 2))
                painter.setBrush(Qt.NoBrush)
                painter.drawEllipse(spot, dot + 2.5, dot + 2.5)
            if index == at_detector:
                painter.setPen(QPen(QColor(30, 170, 60), 2))
                painter.setBrush(Qt.NoBrush)
                painter.drawEllipse(spot, dot + 2.5, dot + 2.5)

        spot = self._empty_center()
        empty_dot = dot * 0.62
        painter.setPen(QPen(QColor(110, 110, 110), 1))
        painter.setBrush(QBrush(QColor(200, 120, 40)))
        painter.drawEllipse(spot, empty_dot, empty_dot)
        painter.setPen(QColor(255, 255, 255))
        painter.drawText(
            QRectF(spot.x() - empty_dot, spot.y() - empty_dot, 2 * empty_dot, 2 * empty_dot),
            Qt.AlignCenter,
            "E",
        )
        if at_empty:
            painter.setPen(QPen(QColor(220, 40, 40), 2))
            painter.setBrush(Qt.NoBrush)
            painter.drawEllipse(spot, empty_dot + 2.5, empty_dot + 2.5)
        if at_detector_empty:
            painter.setPen(QPen(QColor(30, 170, 60), 2))
            painter.setBrush(Qt.NoBrush)
            painter.drawEllipse(spot, empty_dot + 2.5, empty_dot + 2.5)

        painter.setPen(text_color)
        font.setPixelSize(10)
        painter.setFont(font)
        if getattr(self, "center_label", None):
            middle = self.center_label
        elif self.position_deg is None:
            middle = "not homed"
        else:
            middle = "%.1f°" % (self.position_deg % 360.0)
        painter.drawText(QRectF(center.x() - 50, center.y() - 30, 100, 20), Qt.AlignCenter, middle)
        font.setPixelSize(9)
        painter.setFont(font)
        painter.drawText(
            QRectF(center.x() - 50, center.y() - 8, 100, 40),
            Qt.AlignCenter,
            "B  Background\nE  Empty\nA  AgBh",
        )
        painter.end()

    def mouseMoveEvent(self, event):
        index = self._index_at(event.pos())
        if index is None:
            self.setToolTip("")
            return
        if index == EMPTY_INDEX:
            self.setToolTip("Empty  %.1f° (between Background and AgBh)" % empty_angle_deg())
            return
        note = "" if self.available[index] else " (no image)"
        self.setToolTip("%s  %d°%s" % (sample_name(index), int(index * SAMPLE_STEP_DEG), note))

    def mousePressEvent(self, event):
        index = self._index_at(event.pos())
        if index == EMPTY_INDEX:
            self.selected = index
            self.update()
            self._on_pick(index)
            return
        if index is None or not (self.available[index] or self.pick_any):
            return
        self.selected = index
        self.update()
        self._on_pick(index)
