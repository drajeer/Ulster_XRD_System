"""Live optical-camera view for the main window."""

import ctypes
import threading
import uuid
from ctypes import (
    HRESULT,
    POINTER,
    WINFUNCTYPE,
    c_ubyte,
    c_uint16,
    c_uint32,
    c_void_p,
    windll,
)

import cv2
from difra.gui.qt_compat import Qt, QTimer
from difra.gui.qt_compat import QImage, QPixmap
from difra.gui.qt_compat import QCheckBox, QHBoxLayout, QLabel, QVBoxLayout, QWidget

CAMERA_NAME = "HHD8300-P"
_mf_started = False
_mf_lock = threading.Lock()


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", c_uint32),
        ("Data2", c_uint16),
        ("Data3", c_uint16),
        ("Data4", c_ubyte * 8),
    ]


def _guid(text):
    parsed = uuid.UUID(text)
    item = _GUID()
    item.Data1 = parsed.time_low
    item.Data2 = parsed.time_mid
    item.Data3 = parsed.time_hi_version
    for index, byte in enumerate(parsed.bytes[8:]):
        item.Data4[index] = byte
    return item


def _method(obj, index, restype, argtypes):
    table = ctypes.cast(obj, POINTER(c_void_p))[0]
    return ctypes.cast(ctypes.cast(table, POINTER(c_void_p))[index], WINFUNCTYPE(restype, *argtypes))


def list_video_devices():
    """Return [(index, friendly name), ...] the same way the stage GUI does."""
    global _mf_started
    with _mf_lock:
        ole32 = windll.ole32
        ole32.CoInitializeEx(None, 2)
        mfplat = windll.mfplat
        mf = windll.mf
        if not _mf_started:
            hr = mfplat.MFStartup(0x00020070, 0)
            if hr < 0:
                raise RuntimeError("Media Foundation startup failed")
            _mf_started = True
        mfplat.MFCreateAttributes.argtypes = [POINTER(c_void_p), c_uint32]
        mfplat.MFCreateAttributes.restype = HRESULT
        attrs = c_void_p()
        hr = mfplat.MFCreateAttributes(ctypes.byref(attrs), 1)
        if hr < 0 or not attrs.value:
            raise RuntimeError("Media Foundation attributes failed")
        source_type = _guid("c60ac5fe-252a-478f-a0ef-bc8fa5f7cad3")
        video_type = _guid("8ac3587a-4ae7-42d8-99e0-0a6013eef90f")
        name_key = _guid("60d0e559-52f8-4fa2-bbce-acdb34a8ec01")
        set_guid = _method(attrs, 24, HRESULT, [c_void_p, POINTER(_GUID), POINTER(_GUID)])
        hr = set_guid(attrs, ctypes.byref(source_type), ctypes.byref(video_type))
        if hr < 0:
            raise RuntimeError("Could not select video devices")
        mf.MFEnumDeviceSources.argtypes = [c_void_p, POINTER(POINTER(c_void_p)), POINTER(c_uint32)]
        mf.MFEnumDeviceSources.restype = HRESULT
        found = POINTER(c_void_p)()
        count = c_uint32()
        hr = mf.MFEnumDeviceSources(attrs, ctypes.byref(found), ctypes.byref(count))
        if hr < 0:
            raise RuntimeError("Camera enumeration failed")
        devices = []
        try:
            for index in range(count.value):
                activate = found[index]
                get_string = _method(
                    activate,
                    13,
                    HRESULT,
                    [c_void_p, POINTER(_GUID), POINTER(c_void_p), POINTER(c_uint32)],
                )
                text = c_void_p()
                length = c_uint32()
                hr = get_string(activate, ctypes.byref(name_key), ctypes.byref(text), ctypes.byref(length))
                name = ctypes.wstring_at(text) if hr >= 0 and text.value else ("Camera %d" % index)
                if text.value:
                    ole32.CoTaskMemFree(text)
                devices.append((index, name))
                release = _method(activate, 2, c_uint32, [c_void_p])
                release(activate)
        finally:
            if found:
                ole32.CoTaskMemFree(found)
            release_attrs = _method(attrs, 2, c_uint32, [c_void_p])
            release_attrs(attrs)
        return devices


class LiveCameraView(QWidget):
    """Show the HHD8300-P camera continuously."""

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.preview = QLabel("Starting camera…")
        self.preview.setAlignment(Qt.AlignCenter)
        self.preview.setStyleSheet("background: #111; color: #ddd;")
        self.preview.setMinimumSize(320, 240)
        layout.addWidget(self.preview, 1)

        flips = QHBoxLayout()
        self.flip_h = QCheckBox("Flip left-right")
        self.flip_v = QCheckBox("Flip up-down")
        flips.addWidget(self.flip_h)
        flips.addWidget(self.flip_v)
        flips.addStretch(1)
        layout.addLayout(flips)

        self.camera = None
        self._frame = None
        self._frame_lock = threading.Lock()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._update_frame)
        self.preview.setText("Camera is off")

    def latest_frame(self):
        """Copy of the newest camera frame, BGR. None when the camera is off."""
        with self._frame_lock:
            if self._frame is None:
                return None
            return self._frame.copy()

    def set_running(self, running):
        if running:
            if self.camera is None:
                self.preview.setText("Starting camera…")
                self._open_named_camera()
            if self.camera is not None and not self.timer.isActive():
                self.timer.start(33)
            return
        self.timer.stop()
        if self.camera is not None:
            self.camera.release()
            self.camera = None
        with self._frame_lock:
            self._frame = None
        self.preview.clear()
        self.preview.setText("Camera is off")

    def _open_named_camera(self):
        try:
            devices = list_video_devices()
        except Exception as exc:
            self.preview.setText("Camera list failed: %s" % exc)
            return
        index = None
        chosen = None
        for dev_index, dev_name in devices:
            if dev_name == CAMERA_NAME or CAMERA_NAME in dev_name:
                index = dev_index
                chosen = dev_name
                break
        if index is None:
            names = ", ".join(name for _index, name in devices) or "none"
            self.preview.setText("%s is not available. Cameras: %s" % (CAMERA_NAME, names))
            return
        cap = cv2.VideoCapture(index, cv2.CAP_MSMF)
        if not cap.isOpened():
            cap.release()
            self.preview.setText("Could not open %s" % chosen)
            return
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1920)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 1080)
        self.camera = cap
        self.preview.setText("")

    def _update_frame(self):
        if self.camera is None:
            return
        ok, frame = self.camera.read()
        if not ok:
            return
        if self.flip_h.isChecked():
            frame = cv2.flip(frame, 1)
        if self.flip_v.isChecked():
            frame = cv2.flip(frame, 0)
        with self._frame_lock:
            self._frame = frame
        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        height, width, channels = rgb.shape
        image = QImage(rgb.data, width, height, channels * width, QImage.Format_RGB888).copy()
        pixmap = QPixmap.fromImage(image).scaled(
            self.preview.size(),
            Qt.KeepAspectRatio,
            Qt.SmoothTransformation,
        )
        self.preview.setPixmap(pixmap)

    def closeEvent(self, event):
        self.shutdown()
        super().closeEvent(event)

    def shutdown(self):
        self.timer.stop()
        if self.camera is not None:
            self.camera.release()
            self.camera = None
        with self._frame_lock:
            self._frame = None


def _qimage(frame):
    """BGR camera frame -> QImage (copied)."""
    rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
    height, width, channels = rgb.shape
    return QImage(rgb.data, width, height, channels * width, QImage.Format_RGB888).copy()


class SampleImageView(QWidget):
    """Sample-disk camera images: all of them as thumbnails, or one large with a title on top."""

    THUMB = 150
    COLUMNS = 4

    def __init__(self, parent=None):
        from difra.gui.qt_compat import QtCore, QtGui, QtWidgets

        super().__init__(parent)
        self._QtCore, self._QtGui, self._QtWidgets = QtCore, QtGui, QtWidgets
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        top = QHBoxLayout()
        self.back_btn = QtWidgets.QPushButton("◀ All images")
        self.back_btn.clicked.connect(self.show_gallery)
        self.back_btn.hide()
        top.addWidget(self.back_btn)
        self.title = QLabel("")
        self.title.setAlignment(Qt.AlignCenter)
        self.title.setStyleSheet("font-weight: bold; font-size: 14px;")
        top.addWidget(self.title, 1)
        layout.addLayout(top)
        self.stack = QtWidgets.QStackedWidget()
        layout.addWidget(self.stack, 1)

        # Gallery: every image taken, in disk order.
        self.scroll = QtWidgets.QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setStyleSheet("background: #111;")
        self.empty = QLabel("No sample images yet. Home the rotation and take images.")
        self.empty.setAlignment(Qt.AlignCenter)
        self.empty.setStyleSheet("background: #111; color: #ddd;")
        self.stack.addWidget(self.empty)
        self.stack.addWidget(self.scroll)

        # One image, large.
        self.preview = QLabel("")
        self.preview.setAlignment(Qt.AlignCenter)
        self.preview.setStyleSheet("background: #111; color: #ddd;")
        self.preview.setMinimumSize(320, 240)
        self.stack.addWidget(self.preview)
        self._image = None
        self._items = []
        self._key = None
        self.source = None  # callable -> [(title, BGR frame)]; set by the main window

    def in_gallery(self):
        return self.stack.currentWidget() is not self.preview

    def show_gallery(self):
        """All images from `source`, as clickable thumbnails."""
        items = list(self.source() if callable(self.source) else self._items)
        self._set_items(items)
        self.back_btn.hide()
        self.title.setText("Disk images (%d) — click one to enlarge" % len(items) if items else "")
        self.stack.setCurrentWidget(self.scroll if items else self.empty)

    def refresh(self):
        """New images arrived: redraw the gallery if it is showing."""
        if self.in_gallery():
            self.show_gallery()

    def _set_items(self, items):
        key = tuple((title, id(frame)) for title, frame in items)
        if key == self._key:
            return
        self._key = key
        self._items = items
        QtCore, QtGui, QtWidgets = self._QtCore, self._QtGui, self._QtWidgets
        grid_host = QWidget()
        grid = QtWidgets.QGridLayout(grid_host)
        grid.setSpacing(6)
        for i, (title, frame) in enumerate(items):
            button = QtWidgets.QToolButton()
            button.setToolButtonStyle(Qt.ToolButtonTextUnderIcon)
            pixmap = QPixmap.fromImage(_qimage(frame)).scaled(
                self.THUMB, self.THUMB, Qt.KeepAspectRatio, Qt.SmoothTransformation
            )
            button.setIcon(QtGui.QIcon(pixmap))
            button.setIconSize(QtCore.QSize(self.THUMB, self.THUMB))
            button.setText(str(title))
            button.setStyleSheet("color: #ddd;")
            button.clicked.connect(lambda _c=False, t=title, f=frame: self.show_image(t, f, from_gallery=True))
            grid.addWidget(button, i // self.COLUMNS, i % self.COLUMNS)
        grid.setRowStretch(len(items) // self.COLUMNS + 1, 1)
        self.scroll.setWidget(grid_host)

    def show_image(self, title, frame, from_gallery=False):
        self.title.setText(str(title))
        self._image = _qimage(frame)
        self.back_btn.setVisible(True)
        self.stack.setCurrentWidget(self.preview)
        self._rescale()

    def _rescale(self):
        if self._image is None:
            return
        pixmap = QPixmap.fromImage(self._image).scaled(
            self.preview.size(),
            Qt.KeepAspectRatio,
            Qt.SmoothTransformation,
        )
        self.preview.setPixmap(pixmap)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._rescale()
