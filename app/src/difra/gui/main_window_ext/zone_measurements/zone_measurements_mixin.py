# zone_measurements/zone_measurements_mixin.py — Ulster: Log dock only
from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtWidgets import QDockWidget, QTabWidget, QVBoxLayout, QWidget

from .detector_param_mixin import DetectorParamMixin
from .session_tab_mixin import SessionTabMixin
from .zone_measurements_logic_mixin import ZoneMeasurementsLogicMixin


class ZoneMeasurementsMixin(
    ZoneMeasurementsLogicMixin, DetectorParamMixin, SessionTabMixin
):
    """
    Aggregator mixin that combines measurement, detector param, and session logic.
    Inherit from this in your main window.
    """

    hardware_state_changed = pyqtSignal(bool)

    def create_zone_measurements(self):
        """
        Entrypoint for all measurement-related UI setup.
        Wraps the tab widget in a Dock. Call this ONCE in your MainWindow __init__!
        """
        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(2, 2, 2, 2)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs)

        self.create_zone_measurements_widget()
        self.setup_detector_param_tabs()
        self.populate_detector_param_tabs()
        self.create_session_tab()

        # Ulster: Session/Archive stay as backend widgets but are not shown as tabs.
        self._ulster_hide_extra_zone_tabs()

        self.zoneMeasurementsDock = QDockWidget("Log", self)
        self.zoneMeasurementsDock.setObjectName("ZoneMeasurementsDock")
        self.zoneMeasurementsDock.setAllowedAreas(Qt.AllDockWidgetAreas)
        self.zoneMeasurementsDock.setFeatures(
            QDockWidget.DockWidgetClosable
            | QDockWidget.DockWidgetMovable
            | QDockWidget.DockWidgetFloatable
        )
        self.zoneMeasurementsDock.setWidget(container)

        try:
            self.zoneMeasurementsDock.setMinimumHeight(110)
        except Exception:
            import logging

            logging.getLogger(__name__).debug(
                "Suppressed exception in zone_measurements_mixin.py",
                exc_info=True,
            )

        self.addDockWidget(Qt.BottomDockWidgetArea, self.zoneMeasurementsDock)

    def _ulster_hide_extra_zone_tabs(self):
        """Keep Log tab only; Session/Archive widgets remain for status helpers."""
        tabs = getattr(self, "tabs", None)
        if tabs is None:
            return
        # Remove every tab that is not the Log page (index 0 from create_zone_measurements_widget).
        # Session/Archive were added after; remove from the end so indices stay stable.
        while tabs.count() > 1:
            widget = tabs.widget(tabs.count() - 1)
            tabs.removeTab(tabs.count() - 1)
            if widget is not None:
                widget.hide()
                widget.setParent(self)  # keep alive for session_info_label etc.
        try:
            tabs.tabBar().hide()
        except Exception:
            pass
        tabs.setCurrentIndex(0)
