# Description: Runtime selection of the application look (widget style, theme, UI scale),
#              persisted across sessions with QSettings.
# Author: Simon Pinches

import os
import pkgutil
import re
import sys
import typing

from PySide6.QtGui import QAction, QActionGroup, QColor, QGuiApplication, QPalette
from PySide6.QtCore import QSettings, Qt
from PySide6.QtWidgets import QApplication, QMainWindow, QMenu, QStyleFactory, QWidget

from iplotlib.core.display import (DisplayScale, DPI_DEADBAND, ENV_SCALE, MODE_AUTO, MODE_FIXED, MODE_OFF,
                                   PLAUSIBLE_DPI, REFERENCE_DPI, clamp, parse_scale_setting, remote_session_markers,
                                   scale_from_metrics)
from iplotLogging import setupLogger as setupLog

logger = setupLog.get_logger(__name__)

STYLE_KEY = 'appearance/style'
THEME_KEY = 'appearance/theme'
SCALE_KEY = 'appearance/ui_scale'
#: Where MINT kept a factor for the next start before 1.6.0. No longer read: each start works the scale out (see
#: start_ui_scale), and a stale one is removed.
QT_SCALE_KEY = 'appearance/qt_scale_factor'
#: What applies until the user picks otherwise.
DEFAULT_SCALE = MODE_AUTO
#: The application font size before any scaling, captured once per process so
#: applying 1.5 twice does not compound. Not persisted: the platform default
#: differs between machines sharing the same settings file.
_base_font_pt = None  # type: typing.Optional[float]

#: Offered in the menu. 'Auto' fits the screen in use (see start_ui_scale).
SCALE_CHOICES = (
    ('Auto', MODE_AUTO),
    ('100% (off)', MODE_OFF),
    ('125%', '1.25'),
    ('150%', '1.5'),
    ('175%', '1.75'),
    ('200%', '2.0'),
)

#: What a session sets for Qt to scale its windows: MINT leaves the scale to it.
_SESSION_SCALING = ('QT_SCALE_FACTOR', 'QT_SCREEN_SCALE_FACTORS', 'QT_FONT_DPI')
#: The height of a 4K desktop: on a remote session, the only one Auto scales (see auto_scale).
UHD_HEIGHT = 2160
#: Atoms every X server predefines: the property holding the X resources of the session, and its type.
_ATOM_RESOURCE_MANAGER = 23
_ATOM_STRING = 31

#: The UI scale this run started with (see start_ui_scale): a choice made since applies from the next start.
_choice_at_start = None  # type: typing.Optional[str]
#: The factor Qt applies to the whole window in this run, set by MINT or by the session; None when the system scales
#: it and MINT the plots (see _apply_scale_of_this_run).
_window_factor = None  # type: typing.Optional[float]


def start_ui_scale(requested: typing.Optional[str], settings: QSettings) -> typing.Optional[float]:
    """Set the scale of the whole window for this run, before the QApplication is built: Qt reads QT_SCALE_FACTOR
    only then, and it is the only lever that scales everything alike: fonts, icons, check boxes, scroll bars,
    spacing and plots.

    The scale is IPLOT_UI_SCALE, else ``requested`` (--ui-scale), else the choice of View > Appearance > UI scale in
    ``settings``, the settings of the application (Auto if none). Auto measures the screen on X11, where nothing
    else scales the window, as on CODAC and SDCC; elsewhere the system does, and MINT leaves it to it. A scale the
    session sets for Qt wins. Returns the factor of the window, None when the system scales it.
    """
    global _choice_at_start, _window_factor
    if settings.contains(QT_SCALE_KEY):
        settings.remove(QT_SCALE_KEY)
    _choice_at_start = str(os.environ.get(ENV_SCALE) or requested or settings.value(SCALE_KEY, DEFAULT_SCALE))
    session = [name for name in _SESSION_SCALING if os.environ.get(name)]
    if session:
        _window_factor = _number(os.environ.get('QT_SCALE_FACTOR'), 1.0)
        logger.info(f"UI scale left to {', '.join(session)}, set by the session")
        return _window_factor
    mode, value = parse_scale_setting(_choice_at_start)
    if mode == MODE_FIXED:
        factor, reason = clamp(value), "chosen"
    elif mode == MODE_OFF:
        factor, reason = 1.0, "off"
    else:
        metrics = x11_screen_metrics()
        if metrics is None:
            _window_factor = None
            return None
        factor, reason = auto_scale(metrics)
    _window_factor = factor
    if factor != 1.0:
        os.environ['QT_SCALE_FACTOR'] = f"{factor:g}"
    logger.info(f"UI scale {factor:g} for the whole window ({reason})")
    return factor


def auto_scale(metrics: dict) -> typing.Tuple[float, str]:
    """The scale Auto gives a screen that nothing else scales, and why. A desktop that scales (Xft.dpi) is left to
    Qt. A local screen that tells its size gets its pixel density, as iplotlib works it out. A remote one (NoMachine,
    SSH) doesn't tell it, and only a 4K desktop gets 2: a wide one 1440 pixels high is a 27 to 34 inch screen that
    needs none."""
    logical = float(metrics.get('logical_dpi') or 0.0)
    if logical >= REFERENCE_DPI * DPI_DEADBAND:
        return 1.0, f"the desktop scales it, Xft.dpi {logical:g}"
    remote = metrics.get('remote_markers') or []
    physical = float(metrics.get('physical_dpi') or 0.0)
    if not remote and PLAUSIBLE_DPI[0] <= physical <= PLAUSIBLE_DPI[1]:
        return scale_from_metrics(metrics)
    width, height = int(metrics.get('width_px') or 0), int(metrics.get('height_px') or 0)
    factor = 2.0 if height >= UHD_HEIGHT else 1.0
    why = f"remote session ({', '.join(remote)})" if remote else "no screen size reported"
    return factor, f"{why}; {width}x{height} -> {factor:g}"


def x11_screen_metrics() -> typing.Optional[dict]:
    """What auto_scale needs to know of the screen, asked to the X server before Qt starts: None where Qt won't draw
    on X11 (Windows, macOS, Wayland, offscreen) or the server can't be asked."""
    platform = os.environ.get('QT_QPA_PLATFORM', '')
    display = os.environ.get('DISPLAY', '')
    if (not sys.platform.startswith('linux') or not display or (platform and not platform.startswith('xcb'))
            or (not platform and os.environ.get('WAYLAND_DISPLAY'))):
        return None
    try:
        width, height, width_mm, resources = ask_x_server(display)
    except Exception as e:
        logger.info(f"UI scale: the X server could not tell the size of the screen ({e}), so only the plots follow it")
        return None
    return {
        'available': True,
        'device_pixel_ratio': 1.0,
        'logical_dpi': xft_dpi(resources) or REFERENCE_DPI,
        'physical_dpi': width * 25.4 / width_mm if width_mm else 0.0,
        'width_px': width,
        'height_px': height,
        'remote_markers': remote_session_markers(),
    }


def ask_x_server(display: str) -> typing.Tuple[int, int, int, str]:
    """The width and height in pixels and the width in millimetres of the screen of ``display``, and the X resources
    of the session. Asked with libxcb: Xlib called before Qt calls XInitThreads is unsafe with a libX11 before 1.8,
    as that of RHEL 8 and 9."""
    import ctypes
    import ctypes.util

    class Screen(ctypes.Structure):
        _fields_ = [('root', ctypes.c_uint32), ('default_colormap', ctypes.c_uint32),
                    ('white_pixel', ctypes.c_uint32), ('black_pixel', ctypes.c_uint32),
                    ('current_input_masks', ctypes.c_uint32), ('width_in_pixels', ctypes.c_uint16),
                    ('height_in_pixels', ctypes.c_uint16), ('width_in_millimeters', ctypes.c_uint16),
                    ('height_in_millimeters', ctypes.c_uint16), ('min_installed_maps', ctypes.c_uint16),
                    ('max_installed_maps', ctypes.c_uint16), ('root_visual', ctypes.c_uint32),
                    ('backing_stores', ctypes.c_uint8), ('save_unders', ctypes.c_uint8),
                    ('root_depth', ctypes.c_uint8), ('allowed_depths_len', ctypes.c_uint8)]

    class Screens(ctypes.Structure):
        _fields_ = [('data', ctypes.POINTER(Screen)), ('rem', ctypes.c_int), ('index', ctypes.c_int)]

    class Cookie(ctypes.Structure):
        _fields_ = [('sequence', ctypes.c_uint)]

    xcb = ctypes.CDLL(ctypes.util.find_library('xcb') or 'libxcb.so.1')
    libc = ctypes.CDLL(None)
    xcb.xcb_connect.restype = ctypes.c_void_p
    xcb.xcb_connect.argtypes = [ctypes.c_char_p, ctypes.POINTER(ctypes.c_int)]
    xcb.xcb_connection_has_error.argtypes = [ctypes.c_void_p]
    xcb.xcb_get_setup.restype = ctypes.c_void_p
    xcb.xcb_get_setup.argtypes = [ctypes.c_void_p]
    xcb.xcb_setup_roots_iterator.restype = Screens
    xcb.xcb_setup_roots_iterator.argtypes = [ctypes.c_void_p]
    xcb.xcb_screen_next.argtypes = [ctypes.POINTER(Screens)]
    xcb.xcb_get_property.restype = Cookie
    xcb.xcb_get_property.argtypes = [ctypes.c_void_p, ctypes.c_uint8, ctypes.c_uint32, ctypes.c_uint32,
                                     ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32]
    xcb.xcb_get_property_reply.restype = ctypes.c_void_p
    xcb.xcb_get_property_reply.argtypes = [ctypes.c_void_p, Cookie, ctypes.c_void_p]
    xcb.xcb_get_property_value.restype = ctypes.c_void_p
    xcb.xcb_get_property_value.argtypes = [ctypes.c_void_p]
    xcb.xcb_get_property_value_length.argtypes = [ctypes.c_void_p]
    xcb.xcb_disconnect.argtypes = [ctypes.c_void_p]
    libc.free.argtypes = [ctypes.c_void_p]

    number = ctypes.c_int(0)
    # Never NULL: a connection that failed says so in xcb_connection_has_error, and is freed all the same.
    connection = xcb.xcb_connect(display.encode(), ctypes.byref(number))
    try:
        if xcb.xcb_connection_has_error(connection):
            raise OSError(f"cannot connect to {display}")
        screens = xcb.xcb_setup_roots_iterator(xcb.xcb_get_setup(connection))
        if not 0 <= number.value < screens.rem:
            raise OSError(f"{display} has no screen {number.value}")
        for _ in range(number.value):
            xcb.xcb_screen_next(ctypes.byref(screens))
        screen = screens.data.contents
        cookie = xcb.xcb_get_property(connection, 0, screen.root, _ATOM_RESOURCE_MANAGER, _ATOM_STRING, 0, 1 << 16)
        reply = xcb.xcb_get_property_reply(connection, cookie, None)
        resources = ''
        if reply:
            try:
                length = xcb.xcb_get_property_value_length(reply)
                resources = ctypes.string_at(xcb.xcb_get_property_value(reply), length).decode('utf-8', 'replace')
            finally:
                libc.free(reply)
        return screen.width_in_pixels, screen.height_in_pixels, screen.width_in_millimeters, resources
    finally:
        xcb.xcb_disconnect(connection)


def xft_dpi(resources: str) -> float:
    """The Xft.dpi of the X resources of a session: how a desktop that scales (GNOME, KDE) tells it. 0 if none."""
    match = re.search(r'^Xft\.dpi:\s*([0-9.]+)\s*$', resources or '', re.MULTILINE)
    return _number(match.group(1) if match else None, 0.0)


def _number(text, default: float) -> float:
    try:
        return float(text)
    except (TypeError, ValueError):
        return default


def scale_pinned_by_env() -> bool:
    """True when IPLOT_UI_SCALE pins the scale, making the menu inoperative."""
    return bool(os.environ.get(ENV_SCALE))


def base_font_pt() -> float:
    """The application font size before any scaling was applied."""
    global _base_font_pt
    if _base_font_pt is None:
        size = QApplication.font().pointSizeF()
        # A pixel-sized font gives pointSizeF() == -1.
        _base_font_pt = size if size > 0 else 9.0
    return _base_font_pt


def _set_style_sheets_again():
    """Make the widgets with a style sheet of their own take the font and palette in effect: they keep those they
    were polished with until the sheet is set again."""
    for widget in QApplication.allWidgets():
        if widget.styleSheet():
            widget.setStyleSheet(widget.styleSheet())


def _styled(widget: QWidget) -> bool:
    """Whether a style sheet applies to a widget: that of the application, its own or that of a parent."""
    if QApplication.instance().styleSheet():
        return True
    while widget is not None:
        if widget.styleSheet():
            return True
        widget = widget.parentWidget()
    return False


def _inherit_palettes_again():
    """Make the widgets left marked as styled take the palette in effect. Removing the style sheet of the
    application sometimes leaves one, as the menu bar, marked as styled by it, which keeps it with the palette
    from before: setting a style sheet of its own and none clears the mark."""
    for widget in QApplication.allWidgets():
        if (widget.testAttribute(Qt.WidgetAttribute.WA_StyleSheet)
                and not widget.testAttribute(Qt.WidgetAttribute.WA_SetPalette) and not _styled(widget)):
            widget.setStyleSheet(' ')
            widget.setStyleSheet('')
            widget.setPalette(QPalette())


def _apply_scale_of_this_run():
    """Scale the plots and the widget font as this run started (see start_ui_scale): none of them when Qt scales the
    whole window. When the system does, the plots as Auto says; when nothing does, as a run started without
    start_ui_scale, the plots, and the widget font for a percentage."""
    global _choice_at_start
    if _choice_at_start is None:
        _choice_at_start = str(QSettings().value(SCALE_KEY, DEFAULT_SCALE))
    scale = DisplayScale.instance()
    if _window_factor is not None:
        # The plots are scaled with the rest of the window: scaled again, their text would be too large.
        scale.configure(mode=MODE_OFF, force=True)
        font_factor = 1.0
        how = f"{_window_factor:g} for the whole window"
    else:
        mode, value = parse_scale_setting(_choice_at_start)
        factor = scale.configure(mode=mode, value=value)
        # scale.mode rather than mode: IPLOT_UI_SCALE, when set, wins over the request.
        font_factor = factor if scale.mode == MODE_FIXED else 1.0
        how = f"{factor:g} for the plots, {font_factor:g} for the widgets ({scale.reason})"
    font = QApplication.font()
    size = base_font_pt() * font_factor
    if abs(font.pointSizeF() - size) > 1e-6:
        # Only when it changes, so a session at 100% keeps the platform font untouched.
        font.setPointSizeF(size)
        QApplication.instance().setFont(font)
        # Qt documents setFont as not meant for style-sheet driven widgets: one with a sheet of its own keeps the
        # font it was polished with.
        _set_style_sheets_again()
    logger.info(f"UI scale {how}")


def choose_ui_scale(value) -> str:
    """Keep a choice of View > Appearance > UI scale. Qt sets the scale of the window only when the application
    starts (see start_ui_scale), so it applies from the next start. Returns what to tell the user: '' if the choice
    is the one in use."""
    value = value if isinstance(value, str) else f"{value:g}"
    QSettings().setValue(SCALE_KEY, value)
    if _choice_at_start is None or parse_scale_setting(value) == parse_scale_setting(_choice_at_start):
        return ''
    label = next((name for name, choice in SCALE_CHOICES if choice == value), value)
    return f"The UI scale changes to {label} the next time MINT starts"

# None is the look of the widget style in light colours, Dark the same look in dark ones and Auto either, as the
# system has it. Light is a style sheet shipped in mint/gui/themes/light.qss.
THEME_NONE = 'None'
THEME_DARK = 'Dark'
THEME_LIGHT = 'Light'
THEME_AUTO = 'Auto'
THEMES = (THEME_DARK, THEME_LIGHT, THEME_AUTO)
#: The theme in use, whether a change of the colour scheme of the system reaches _follow_system, whether the
#: application palette is one set here instead of that of the platform, and the style that a dark theme replaced.
_theme = THEME_NONE
_following_system = False
_palette_set = False
_light_only_style = None
#: Styles that draw their controls light whatever the palette.
_LIGHT_ONLY_STYLES = ('windowsvista',)

#: The dark palette that Qt gives the Fusion style on Windows, for the platforms that cannot switch to a dark
#: colour scheme: Linux desktops that do not tell one, the offscreen platform.
_DARK_PALETTE = {
    'Window': '#1e1e1e', 'WindowText': '#ffffff', 'Base': '#2d2d2d', 'AlternateBase': '#343434',
    'ToolTipBase': '#3c3c3c', 'ToolTipText': '#d4d4d4', 'PlaceholderText': '#80ffffff', 'Text': '#ffffff',
    'Button': '#3c3c3c', 'ButtonText': '#ffffff', 'BrightText': '#65bcff', 'Light': '#787878',
    'Midlight': '#5a5a5a', 'Mid': '#282828', 'Dark': '#1e1e1e', 'Shadow': '#000000', 'Highlight': '#0078d4',
    'HighlightedText': '#ffffff', 'Link': '#65bcff', 'LinkVisited': '#32a6ff', 'Accent': '#32a6ff',
}
_DARK_PALETTE_DISABLED = {'WindowText': '#9d9d9d', 'Text': '#9d9d9d', 'ButtonText': '#9d9d9d', 'Base': '#1e1e1e'}


def is_dark(palette: typing.Optional[QPalette] = None) -> bool:
    """Whether a palette, the application's by default, draws light text on a dark window."""
    palette = QGuiApplication.palette() if palette is None else palette
    return (palette.color(QPalette.ColorRole.Window).lightness()
            < palette.color(QPalette.ColorRole.WindowText).lightness())


def blend(a, b, t: float) -> QColor:
    """The colour a fraction `t` of the way from colour `a` to colour `b`."""
    a, b = QColor(a), QColor(b)
    return QColor.fromRgbF(*(x + (y - x) * t for x, y in zip(a.getRgbF()[:3], b.getRgbF()[:3])))


def secondary_text_color(palette: QPalette) -> str:
    """The colour of secondary text, as hints are, on the window: with the contrast WCAG AA asks of text."""
    return blend(palette.color(QPalette.ColorRole.Window), palette.color(QPalette.ColorRole.WindowText), 0.6).name()


def _dark_palette() -> QPalette:
    palette = QPalette()
    for role, colour in _DARK_PALETTE.items():
        palette.setColor(getattr(QPalette.ColorRole, role), QColor(colour))
    for role, colour in _DARK_PALETTE_DISABLED.items():
        palette.setColor(QPalette.ColorGroup.Disabled, getattr(QPalette.ColorRole, role), QColor(colour))
    return palette


def _set_colour_scheme(theme: str):
    """Ask the platform for the colour scheme of a theme, as Qt recommends, and set the palette of that scheme where
    the platform keeps the other one."""
    global _palette_set, _light_only_style
    hints = QGuiApplication.styleHints()
    if theme == THEME_AUTO:
        hints.unsetColorScheme()
        dark = hints.colorScheme() == Qt.ColorScheme.Dark
    else:
        dark = theme == THEME_DARK
        hints.setColorScheme(Qt.ColorScheme.Dark if dark else Qt.ColorScheme.Light)
    app = QApplication.instance()
    if dark and app.style().name().lower() in _LIGHT_ONLY_STYLES:
        # Its controls are light whatever the palette: dark, the look is that of Fusion, which Qt gives dark palettes.
        _light_only_style = app.style().name()
        QApplication.setStyle('Fusion')
    elif not dark and _light_only_style:
        QApplication.setStyle(_light_only_style)
        _light_only_style = None
    if _palette_set:
        # The palette of the platform, which follows the scheme: one set for another theme would stay.
        app.setPalette(QPalette())
        _palette_set = False
    palette = app.palette()
    if dark and not is_dark(palette):
        palette = _dark_palette()
    elif dark:
        # The dark palettes of Qt for Windows give a window that is not active the accent and the selection in the
        # colour of the window, which hides a checked radio button: they keep those of an active one.
        palette = QPalette(palette)
        for role in (QPalette.ColorRole.Accent, QPalette.ColorRole.Highlight):
            palette.setColor(QPalette.ColorGroup.Inactive, role, palette.color(QPalette.ColorGroup.Active, role))
    elif is_dark(palette):
        # The platform stays dark: the light palette of the style.
        palette = app.style().standardPalette()
    if palette != app.palette():
        app.setPalette(palette)
        _palette_set = True


def _follow_system(_scheme=None):
    if _theme == THEME_AUTO:
        _set_colour_scheme(THEME_AUTO)


def _set_theme(name: str) -> bool:
    """Apply a theme (see THEMES); False if there is none of that name."""
    global _theme, _following_system
    if name == THEME_LIGHT:
        qss = _load_theme(name)
        if qss is None:
            return False
    elif name in (THEME_NONE, THEME_DARK, THEME_AUTO):
        qss = ''
    else:
        return False
    if not _following_system:
        QGuiApplication.styleHints().colorSchemeChanged.connect(_follow_system)
        _following_system = True
    _theme = name
    _set_colour_scheme(name)
    QApplication.instance().setStyleSheet(qss)
    _inherit_palettes_again()
    _set_style_sheets_again()
    return True


def apply_style(name: str):
    """Switch the widget style at runtime and persist the choice."""
    if QApplication.setStyle(name) is None:
        logger.warning(f"Unknown widget style: {name}")
        return
    QSettings().setValue(STYLE_KEY, name)
    # A new style sets back the palette of the platform.
    _set_colour_scheme(_theme)


def _load_theme(name: str) -> typing.Optional[str]:
    try:
        data = pkgutil.get_data('mint.gui', f'themes/{name.lower()}.qss')
    except (FileNotFoundError, OSError):
        data = None
    return data.decode('utf-8') if data is not None else None


def apply_theme(name: str):
    """Switch the theme at runtime and persist the choice."""
    if not _set_theme(name):
        logger.warning(f"Unknown theme: {name}")
        return
    QSettings().setValue(THEME_KEY, name)
    if name == THEME_LIGHT:
        # A style sheet can carry font settings, so re-assert the scaled font.
        _apply_scale_of_this_run()


def restore_appearance():
    """Re-apply the persisted appearance. Call once, right after the QApplication is created."""
    settings = QSettings()
    # Capture the untouched font before a theme style sheet can change it.
    base_font_pt()
    style = settings.value(STYLE_KEY)
    if style and QApplication.setStyle(style) is None:
        # self-heal legacy/renamed style names so settings and menu state stay consistent
        logger.warning(f"Persisted widget style is not available, resetting it: {style}")
        settings.remove(STYLE_KEY)
    theme = settings.value(THEME_KEY) or THEME_NONE
    if not _set_theme(theme):
        # self-heal legacy/renamed theme names so settings and menu state stay consistent
        logger.warning(f"Persisted theme is not available, resetting it: {theme}")
        settings.setValue(THEME_KEY, THEME_NONE)
        _set_theme(THEME_NONE)
    _apply_scale_of_this_run()


class MTAppearanceMenu(QMenu):
    """An 'Appearance' menu offering the built-in widget styles and style-sheet themes."""

    def __init__(self, parent=None):
        super().__init__("&Appearance", parent)

        # submenus are created with an explicit parent and kept as attributes: the menus returned
        # by QMenu.addMenu(str) are owned by the Python wrapper and get garbage-collected
        self._style_menu = QMenu("&Style", self)
        self.addMenu(self._style_menu)
        style_group = QActionGroup(self)
        # when a style-sheet theme is active QApplication.style() is an anonymous
        # QStyleSheetStyle wrapper, so prefer the persisted choice over its objectName;
        # a legacy/unknown persisted name falls back to the live style
        current_style = QSettings().value(STYLE_KEY, '') or QApplication.style().objectName()
        if current_style.lower() not in (k.lower() for k in QStyleFactory.keys()):
            current_style = QApplication.style().objectName()
        for name in QStyleFactory.keys():
            action = QAction(name, self)
            action.setCheckable(True)
            action.setChecked(name.lower() == current_style.lower())
            action.triggered.connect(lambda checked=False, n=name: apply_style(n))
            style_group.addAction(action)
            self._style_menu.addAction(action)

        self._theme_menu = QMenu("&Theme", self)
        self.addMenu(self._theme_menu)
        theme_group = QActionGroup(self)
        current_theme = QSettings().value(THEME_KEY, THEME_NONE)
        if current_theme not in (THEME_NONE,) + THEMES:
            # legacy/unknown persisted value: nothing would be applied, so show 'None' as checked
            current_theme = THEME_NONE
        for name in (THEME_NONE,) + THEMES:
            action = QAction(name, self)
            action.setCheckable(True)
            action.setChecked(name == current_theme)
            action.triggered.connect(lambda checked=False, n=name: apply_theme(n))
            theme_group.addAction(action)
            self._theme_menu.addAction(action)

        self._scale_menu = QMenu("UI &scale", self)
        self.addMenu(self._scale_menu)
        scale_group = QActionGroup(self)
        current_scale = str(QSettings().value(SCALE_KEY, DEFAULT_SCALE))
        if current_scale not in (value for _, value in SCALE_CHOICES):
            current_scale = DEFAULT_SCALE
        for label, value in SCALE_CHOICES:
            action = QAction(label, self)
            action.setCheckable(True)
            action.setChecked(value == current_scale)
            action.triggered.connect(lambda checked=False, v=value: self._choose_scale(v))
            scale_group.addAction(action)
            self._scale_menu.addAction(action)
        if scale_pinned_by_env():
            # An IPLOT_UI_SCALE override wins over the menu; say so rather than
            # offering choices that silently do nothing.
            self._scale_menu.setEnabled(False)
            self._scale_menu.setTitle("UI &scale (set by IPLOT_UI_SCALE)")

    def _choose_scale(self, value):
        note = choose_ui_scale(value)
        if not note:
            return
        logger.info(note)
        window = self.parentWidget()
        while window is not None and not isinstance(window, QMainWindow):
            window = window.parentWidget()
        if window is not None:
            window.statusBar().showMessage(note, 15000)
