"""Visual constants for the Diffra Operator window.

Applied only when DIFRA_OPERATOR=1. Diffra Live does not call this module.

Switch the look by changing THEME below, or set DIFRA_OPERATOR_THEME to
day, ink, or warm before Operator starts. Restart Operator to see it.
"""

import os

from difra.gui.qt_compat import QStyle

FONT_FAMILY = "Segoe UI"
FONT_TITLE = 16
FONT_NORMAL = 13
FONT_SMALL = 11
SPACE = 8

# day follows Azure light, ink follows Azure dark (select colour #007fff).
# warm stays the paper alternative. https://github.com/rdbende/Azure-ttk-theme
THEME = "day"

THEMES = {
    "day": {
        "text": "#000000",
        "muted": "#737373",
        "surface": "#ffffff",
        "panel": "#ffffff",
        "line": "#d0d0d0",
        "hover": "#e6e6e6",
        "accent": "#007fff",
        "accent_pressed": "#0062c3",
        "disabled_text": "#737373",
        "disabled_bg": "#ffffff",
    },
    "ink": {
        "text": "#ffffff",
        "muted": "#aaaaaa",
        "surface": "#333333",
        "panel": "#404040",
        "line": "#555555",
        "hover": "#4a4a4a",
        "accent": "#007fff",
        "accent_pressed": "#0062c3",
        "disabled_text": "#aaaaaa",
        "disabled_bg": "#737373",
    },
    "warm": {
        "text": "#3b2f24",
        "muted": "#7a6a5a",
        "surface": "#f6f1e8",
        "panel": "#fffdf8",
        "line": "#e2d5c4",
        "hover": "#efe4d4",
        "accent": "#0e6b62",
        "accent_pressed": "#0a524b",
        "disabled_text": "#9a8b7a",
        "disabled_bg": "#efe6da",
    },
}

# Status colours already used by the homed badge and warnings. Kept distinct.
STATUS_READY = "#1e8e3e"
STATUS_IDLE = "#8a8a8a"
STATUS_WARN = "#c77700"
STATUS_ERROR = "#c5221f"


def theme_name():
    """THEME in this file, unless DIFRA_OPERATOR_THEME names another palette."""
    requested = os.environ.get("DIFRA_OPERATOR_THEME", THEME).strip().lower()
    if requested in THEMES:
        return requested
    return "day"


_palette = THEMES[theme_name()]
TEXT = _palette["text"]
TEXT_MUTED = _palette["muted"]
SURFACE = _palette["surface"]
PANEL = _palette["panel"]
LINE = _palette["line"]
HOVER = _palette["hover"]
ACCENT = _palette["accent"]
ACCENT_PRESSED = _palette["accent_pressed"]
DISABLED_TEXT = _palette["disabled_text"]
DISABLED_BG = _palette["disabled_bg"]

STYLESHEET = """
QWidget {
    font-family: "%s";
    font-size: %dpx;
    color: %s;
}
QMainWindow, TransmissionMapWindow, DetectorViewWindow {
    background: %s;
}
QMainWindow::separator {
    background: %s;
    width: 4px;
    height: 4px;
}
QMainWindow::separator:hover {
    background: %s;
}
QPushButton {
    background: %s;
    color: %s;
    border: 1px solid %s;
    border-radius: 4px;
    padding: 4px 8px;
}
QPushButton:hover {
    background: %s;
    border-color: %s;
}
QPushButton:pressed {
    background: %s;
}
QPushButton:disabled {
    color: %s;
    background: %s;
    border-color: %s;
}
QPushButton#operatorPrimary {
    background: %s;
    color: #ffffff;
    border-color: %s;
    font-size: %dpx;
}
QPushButton#operatorPrimary:hover {
    background: %s;
}
QPushButton#operatorPrimary:pressed {
    background: %s;
}
QPushButton#operatorPrimary:disabled {
    color: %s;
    background: %s;
    border-color: %s;
}
QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox {
    background: %s;
    color: %s;
    border: 1px solid %s;
    border-radius: 4px;
    padding: 2px 6px;
    min-height: 16px;
}
QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus {
    border: 1px solid %s;
}
QLineEdit:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled, QComboBox:disabled {
    color: %s;
    background: %s;
}
QCheckBox {
    spacing: 8px;
}
QCheckBox:disabled {
    color: %s;
}
QLabel {
    background: transparent;
}
QLabel#operatorStatus {
    color: %s;
}
QLabel#operatorHint {
    font-size: %dpx;
    color: %s;
}
QProgressBar {
    background: %s;
    border: 1px solid %s;
    border-radius: 4px;
    text-align: center;
}
QProgressBar::chunk {
    background: %s;
}
QToolTip {
    font-family: "%s";
    font-size: %dpx;
    color: %s;
    background: %s;
    border: 1px solid %s;
    padding: 8px;
}
""" % (
    FONT_FAMILY, FONT_NORMAL, TEXT,
    SURFACE,
    LINE,
    ACCENT,
    PANEL, TEXT, LINE,
    HOVER, LINE,
    HOVER,
    DISABLED_TEXT, DISABLED_BG, LINE,
    ACCENT, ACCENT, FONT_TITLE,
    ACCENT_PRESSED,
    ACCENT_PRESSED,
    DISABLED_TEXT, DISABLED_BG, LINE,
    PANEL, TEXT, LINE,
    ACCENT,
    DISABLED_TEXT, DISABLED_BG,
    DISABLED_TEXT,
    TEXT,
    FONT_SMALL, TEXT_MUTED,
    SURFACE, LINE,
    ACCENT,
    FONT_FAMILY, FONT_SMALL, TEXT, PANEL, LINE,
)


def apply_operator_chrome(widget):
    """Stylesheet only. Does not connect signals or move widgets."""
    if widget is None:
        return
    widget.setStyleSheet(STYLESHEET)


# Same grey as the Operator window around the plots (Windows panel colour).
PLOT_BG = "#f0f0f0"


def paint_plot(figure, *axes):
    """Match the Operator window grey. Live never calls this."""
    if figure is not None:
        figure.patch.set_facecolor(PLOT_BG)
        canvas = getattr(figure, "canvas", None)
        if canvas is not None and hasattr(canvas, "setStyleSheet"):
            canvas.setStyleSheet("background: %s; border: none;" % PLOT_BG)
    for ax in axes:
        if ax is None:
            continue
        ax.set_facecolor(PLOT_BG)
        legend = ax.get_legend()
        if legend is None:
            continue
        frame = legend.get_frame()
        frame.set_facecolor(PLOT_BG)
        frame.set_edgecolor(PLOT_BG)


def space_layouts(widget):
    """8 px gap on this widget's layout and the rows inside it."""
    layout = widget.layout() if widget is not None else None
    _space(layout, 0)


def _space(layout, level):
    if layout is None or level > 2:
        return
    if level == 0:
        layout.setContentsMargins(SPACE, SPACE, SPACE, SPACE)
    layout.setSpacing(SPACE)
    for index in range(layout.count()):
        item = layout.itemAt(index)
        if item is None:
            continue
        _space(item.layout(), level + 1)
        child = item.widget()
        if child is not None:
            _space(child.layout(), level + 1)


def mark_primary(button, kind):
    """Accent colour and a standard icon. The clicked handler is unchanged."""
    if button is None:
        return
    button.setObjectName("operatorPrimary")
    standard = QStyle.SP_MediaPlay if kind == "play" else QStyle.SP_DialogApplyButton
    button.setIcon(button.style().standardIcon(standard))


def tip_if_empty(widget, text):
    if widget is not None and not widget.toolTip():
        widget.setToolTip(text)
