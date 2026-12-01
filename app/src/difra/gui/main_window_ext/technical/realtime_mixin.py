import queue

import numpy as np


def _tm():
    from difra.gui.main_window_ext import technical_measurements as tm

    return tm


class TechnicalRealtimeMixin:
    def _toggle_realtime(self, checked: bool):
        if checked:
            self._log_technical_event("Starting real-time measurement display")
            if not self._start_realtime():
                self.rtBtn.blockSignals(True)
                self.rtBtn.setChecked(False)
                self.rtBtn.setText("Real-time")
                self.rtBtn.blockSignals(False)
                return
            self.rtBtn.setText("Stop RT")
        else:
            self._log_technical_event("Stopping real-time measurement display")
            self._stop_realtime()
            self.rtBtn.setText("Real-time")

    def _realtime_window(self):
        panel = getattr(self, "transmission_map_window", None)
        if panel is None:
            return None
        if getattr(panel, "detector_window", None) is None:
            panel.open_detector()
        else:
            panel.detector_window.show()
            panel.detector_window.raise_()
            panel.detector_window.activateWindow()
        panel.detector_window.stop_live()
        return panel.detector_window

    def _start_realtime(self):
        controllers = getattr(self, "detector_controller", None) or {}
        if not isinstance(controllers, dict) or not controllers:
            self._log_technical_event("Real-time needs initialized detectors")
            return False
        window = self._realtime_window()
        if window is None:
            self._log_technical_event("Real-time display is not available")
            return False

        tm = _tm()
        exposure = float(self.integrationTimeSpin.value())
        self._rt_window = window
        self._rt_queue = queue.Queue()
        self._rt_last_frame = {}

        self._plot_timer = tm.QTimer(self)
        self._plot_timer.setInterval(50)
        self._plot_timer.timeout.connect(self._rt_plot_tick)
        self._plot_timer.start()

        def callback(frames_dict):
            for alias, frame in frames_dict.items():
                self._rt_last_frame[alias] = frame
            self._rt_queue.put(True)

        for controller in controllers.values():
            controller.start_stream(callback=callback, exposure=exposure, interval=0.0, frames=1)
        return True

    def _rt_plot_tick(self):
        while True:
            try:
                self._rt_queue.get_nowait()
            except queue.Empty:
                break

        window = getattr(self, "_rt_window", None)
        frames = getattr(self, "_rt_last_frame", None) or {}
        if window is None or not frames:
            return
        left = frames.get("PRIMARY")
        right = frames.get("SECONDARY")
        if left is not None and right is not None:
            from difra.gui.main_window_ext.technical.map_stage import _combine_chips

            image = _combine_chips(np.asarray(left, dtype=np.float64), np.asarray(right, dtype=np.float64))
            window.show_frame(image, "real-time")
            return
        if left is not None:
            window.show_frame(np.asarray(left, dtype=np.float64), "PRIMARY")
        elif right is not None:
            window.show_frame(np.asarray(right, dtype=np.float64), "SECONDARY")

    def _stop_realtime(self):
        controllers = getattr(self, "detector_controller", None) or {}
        if isinstance(controllers, dict):
            for controller in controllers.values():
                try:
                    controller.stop_stream()
                except Exception:
                    pass
        timer = getattr(self, "_plot_timer", None)
        if timer is not None:
            timer.stop()
            self._plot_timer = None
        window = getattr(self, "_rt_window", None)
        if window is not None and window.isVisible():
            window.start_live()
