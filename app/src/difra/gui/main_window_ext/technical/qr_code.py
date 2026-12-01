"""Read the QR code on a sample from its camera photo, for use as the sample name."""

import logging
import re

import numpy as np

logger = logging.getLogger(__name__)

MAX_SIDE_PX = 3000  # upscaled image size limit while retrying
NAME_MAX_CHARS = 64


def _attempts(gray):
    """The photo as it is, then enlarged, thresholded and padded: small or soft codes need help."""
    import cv2

    height, width = gray.shape[:2]
    for scale in (1, 2, 3, 4):
        if scale > 1 and max(height, width) * scale > MAX_SIDE_PX:
            break
        image = gray if scale == 1 else cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
        yield image
        yield cv2.threshold(image, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)[1]
        yield cv2.copyMakeBorder(image, 40, 40, 40, 40, cv2.BORDER_CONSTANT, value=255)


def _nearest_centre(detector, gray):
    """All codes in the image; the one nearest the image centre (the sample in place), or None.

    The neighbouring sample's code is often partly in view too, and the single-code
    reader gives up when it sees two.
    """
    ok, texts, points, _straight = detector.detectAndDecodeMulti(gray)
    if not ok or points is None:
        return None
    height, width = gray.shape[:2]
    centre = np.array([width / 2.0, height / 2.0])
    best = None
    for text, corners in zip(texts, points):
        if not text or not text.strip():
            continue
        distance = float(np.linalg.norm(np.asarray(corners, dtype=float).mean(axis=0) - centre))
        if best is None or distance < best[0]:
            best = (distance, text.strip())
    return best[1] if best else None


def read_qr(image_bgr):
    """QR text in a camera frame (BGR or grey), or None. Mirrored images are tried too."""
    if image_bgr is None:
        return None
    try:
        import cv2

        image = np.asarray(image_bgr)
        if image.dtype != np.uint8:
            image = np.clip(image, 0, 255).astype(np.uint8)
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if image.ndim == 3 else image
        detector = cv2.QRCodeDetector()
        # The disk camera image is mirrored (label text reads backwards).
        for view in (gray, cv2.flip(gray, 1)):
            text = _nearest_centre(detector, view)
            if text:
                return text
            for attempt in _attempts(view):
                text, _points, _straight = detector.detectAndDecode(attempt)
                if text and text.strip():
                    return text.strip()
    except Exception:
        logger.warning("QR code reading failed", exc_info=True)
    return None


def name_from_qr(text):
    """A file- and container-safe sample name from QR text, or None."""
    if not text:
        return None
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(text).strip()).strip("._")
    return safe[:NAME_MAX_CHARS] or None
