"""Tests for the View > Appearance machinery (mint.gui.mtAppearance).

Covers runtime switching of the widget style, the bundled QSS themes and the
UI scale, persistence of the choices via QSettings, their restoration in a
fresh session (restore_appearance), normalization of legacy/unknown persisted
values, and the menu actions actually driving the appearance.

QSettings is redirected to a temporary directory so the tests never read
or write a real user configuration file.
"""

import os
import re
import sys
import tempfile
import unittest
from unittest import mock

from PySide6.QtCore import QSettings, QStandardPaths, Qt
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication, QMainWindow, QStyleFactory, QWidget

from iplotDataAccess.appDataAccess import AppDataAccess
from iplotlib.core.canvas import Canvas
from iplotlib.core.display import DisplayScale
from iplotlib.interface.iplotSignalAdapter import AccessHelper
import mint.gui.mtAppearance as appearance
from mint.app.createApp import APPLICATION, ORGANIZATION, application_settings
from mint.assistant.config import AssistantConfig
from mint.assistant.controller import AssistantController
from mint.gui.mtAppearance import (MTAppearanceMenu, QT_SCALE_KEY, SCALE_KEY, STYLE_KEY, THEME_KEY,
                                   THEME_NONE, THEMES, apply_style, apply_theme, ask_x_server,
                                   base_font_pt, choose_ui_scale, is_dark, restore_appearance,
                                   start_ui_scale, x11_screen_metrics, xft_dpi)
from mint.gui.mtMainWindow import MTMainWindow
from mint.gui.views.mtSignalItemView import MTSignalItemView
from mint.models.accessModes.mtGeneric import MTGenericAccessMode
from mint.models.utils import mtBlueprintParser
from mint.tests.fixtures import write_csv_datasource_config
from mint.tests.qAppSingleton import ensure_qapp

try:
    from iplotWidgets.chatPanel import ChatPanel
except ImportError:  # an iplotWidgets without the chat panel
    ChatPanel = None


class SettingsSandbox(unittest.TestCase):
    """QSettings redirected to a temporary directory, plus menu helpers."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.app = ensure_qapp()
        cls._tmp = tempfile.TemporaryDirectory()
        cls._prev_format = QSettings.defaultFormat()
        QSettings.setDefaultFormat(QSettings.Format.IniFormat)
        QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, cls._tmp.name)
        cls._org, cls._name = cls.app.organizationName(), cls.app.applicationName()
        cls.app.setOrganizationName("ITER-tests")
        cls.app.setApplicationName("MINT-tests")

    @classmethod
    def tearDownClass(cls) -> None:
        cls.app.setOrganizationName(cls._org)
        cls.app.setApplicationName(cls._name)
        # restore the process-wide QSettings defaults changed in setUpClass (QSettings has
        # no getter for the search path, so fall back to the platform config location)
        QSettings.setDefaultFormat(cls._prev_format)
        QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope,
                          QStandardPaths.writableLocation(QStandardPaths.StandardLocation.GenericConfigLocation))
        cls._tmp.cleanup()

    def setUp(self):
        QSettings().clear()
        QApplication.instance().setStyleSheet('')
        self._base_font = QApplication.font()
        DisplayScale.reset()
        appearance._choice_at_start = appearance._window_factor = None

    def tearDown(self):
        # Back to the light palette the other tests draw in.
        apply_theme(THEME_NONE)
        QApplication.instance().setFont(self._base_font)
        DisplayScale.reset()
        appearance._choice_at_start = appearance._window_factor = None

    def _submenu_actions(self, menu: MTAppearanceMenu, title: str):
        # Look the submenu up by title rather than by index: the menu grew a
        # third entry and index-based lookups silently pick the wrong one.
        return next(a.menu().actions() for a in menu.actions() if a.text() == title)

    def _theme_actions(self, menu: MTAppearanceMenu):
        return self._submenu_actions(menu, '&Theme')

    def _style_actions(self, menu: MTAppearanceMenu):
        return self._submenu_actions(menu, '&Style')

    def _scale_actions(self, menu: MTAppearanceMenu):
        return self._submenu_actions(menu, 'UI &scale')


class AppearanceTest(SettingsSandbox):

    def test_apply_style_switches_and_persists(self):
        for name in QStyleFactory.keys():
            apply_style(name)
            self.assertEqual(QApplication.style().objectName().lower(), name.lower())
            self.assertEqual(QSettings().value(STYLE_KEY), name)

    def test_apply_unknown_style_is_rejected(self):
        before = QApplication.style().objectName()
        apply_style('no-such-style')
        self.assertEqual(QApplication.style().objectName(), before)
        self.assertIsNone(QSettings().value(STYLE_KEY))

    def test_apply_theme_switches_and_persists(self):
        apply_theme('Light')
        self.assertIn('MINT light theme', QApplication.instance().styleSheet())
        self.assertEqual(QSettings().value(THEME_KEY), 'Light')
        # Without a system that tells a dark scheme, Auto is light, as None is.
        for name, dark in (('Dark', True), ('Auto', False), (THEME_NONE, False)):
            apply_theme(name)
            self.assertEqual(QApplication.instance().styleSheet(), '')
            self.assertEqual(is_dark(), dark)
            self.assertEqual(QSettings().value(THEME_KEY), name)

    def test_dark_is_the_default_look_in_dark_colours(self):
        style = QApplication.style().name()
        apply_theme('Dark')
        self.assertEqual(QApplication.style().name(), style)
        self.assertEqual(QApplication.instance().styleSheet(), '')
        self.assertTrue(is_dark())
        apply_theme(THEME_NONE)
        self.assertFalse(is_dark())

    def test_a_widget_left_marked_as_styled_takes_the_dark_palette(self):
        # Removing the style sheet of the Light theme sometimes leaves a widget, as the menu bar of MINT, marked as
        # styled, which kept it light in Dark.
        window = QMainWindow()
        bar = window.menuBar()
        bar.addMenu('File')
        apply_theme('Light')
        apply_theme('Auto')
        bar.setAttribute(Qt.WidgetAttribute.WA_StyleSheet, True)
        apply_theme('Dark')
        self.assertTrue(is_dark(bar.palette()))
        window.deleteLater()

    def test_a_theme_sets_no_palette_on_the_widgets_that_inherit_it(self):
        # They take the new one by themselves: setting it on each would be work for every widget of MINT.
        class Counting(QWidget):
            calls = 0

            def setPalette(self, palette):
                Counting.calls += 1
                super().setPalette(palette)

        widget = Counting()
        apply_theme('Light')
        apply_theme('Dark')
        # Qt posts the new palette to a window that was never shown.
        QApplication.processEvents()
        self.assertTrue(is_dark(widget.palette()))
        apply_theme(THEME_NONE)
        QApplication.processEvents()
        self.assertFalse(is_dark(widget.palette()))
        self.assertEqual(Counting.calls, 0)
        widget.deleteLater()

    def test_a_new_style_keeps_the_dark_palette(self):
        apply_theme('Dark')
        apply_style(QStyleFactory.keys()[0])
        self.assertTrue(is_dark())

    @unittest.skipUnless('windowsvista' in QStyleFactory.keys(), 'only on Windows')
    def test_a_style_that_draws_light_controls_is_fusion_while_dark(self):
        apply_style('windowsvista')
        apply_theme('Dark')
        self.assertEqual(QApplication.style().name().lower(), 'fusion')
        apply_theme(THEME_NONE)
        self.assertEqual(QApplication.style().name().lower(), 'windowsvista')

    def test_restore_appearance_reapplies_persisted_choices(self):
        style = QStyleFactory.keys()[-1]
        QSettings().setValue(STYLE_KEY, style)
        restore_appearance()
        self.assertEqual(QApplication.style().objectName().lower(), style.lower())
        # with a theme active QApplication.style() becomes an anonymous QStyleSheetStyle
        # wrapper, so the style name can no longer be asserted alongside
        QSettings().setValue(THEME_KEY, 'Dark')
        restore_appearance()
        self.assertEqual(QApplication.instance().styleSheet(), '')
        self.assertTrue(is_dark())

    def test_restore_appearance_resets_unknown_theme(self):
        QSettings().setValue(THEME_KEY, 'no-such-theme')
        restore_appearance()
        self.assertEqual(QApplication.instance().styleSheet(), '')
        self.assertEqual(QSettings().value(THEME_KEY), THEME_NONE)

    def test_restore_appearance_resets_unknown_style(self):
        before = QApplication.style().objectName()
        QSettings().setValue(STYLE_KEY, 'no-such-style')
        restore_appearance()
        self.assertEqual(QApplication.style().objectName(), before)
        self.assertIsNone(QSettings().value(STYLE_KEY))

    def test_menu_normalizes_unknown_style(self):
        style = QStyleFactory.keys()[0]
        apply_style(style)
        QSettings().setValue(STYLE_KEY, 'no-such-style')
        menu = MTAppearanceMenu()
        checked = [a.text() for a in self._style_actions(menu) if a.isChecked()]
        self.assertEqual(checked, [style])

    def test_menu_reflects_state_and_normalizes_unknown_theme(self):
        menu = MTAppearanceMenu()
        self.assertEqual([a.text() for a in menu.actions()], ['&Style', '&Theme', 'UI &scale'])
        self.assertEqual([a.text() for a in self._theme_actions(menu)], [THEME_NONE, 'Dark', 'Light', 'Auto'])
        checked = [a.text() for a in self._theme_actions(menu) if a.isChecked()]
        self.assertEqual(checked, [THEME_NONE])

        QSettings().setValue(THEME_KEY, 'no-such-theme')
        menu = MTAppearanceMenu()
        checked = [a.text() for a in self._theme_actions(menu) if a.isChecked()]
        self.assertEqual(checked, [THEME_NONE])

    def test_menu_style_checkmark_survives_active_theme(self):
        style = QStyleFactory.keys()[0]
        apply_style(style)
        apply_theme('Dark')
        menu = MTAppearanceMenu()
        checked = [a.text() for a in self._style_actions(menu) if a.isChecked()]
        self.assertEqual(checked, [style])

    def test_menu_action_applies_theme(self):
        menu = MTAppearanceMenu()
        dark = next(a for a in self._theme_actions(menu) if a.text() == 'Dark')
        dark.trigger()
        self.assertTrue(is_dark())
        self.assertEqual(QSettings().value(THEME_KEY), 'Dark')


class SignalTableGridTest(SettingsSandbox):

    def test_the_grid_shows_where_mid_is_as_light_as_base(self):
        # As the palette of SDCC, where the cells of the variables table did not show.
        palette = QApplication.palette()
        base = palette.color(QPalette.ColorRole.Base)
        palette.setColor(QPalette.ColorRole.Mid, base)
        QApplication.setPalette(palette)
        self.addCleanup(QApplication.setPalette, QPalette())
        view = MTSignalItemView()
        grid = QColor(re.search(r'gridline-color: (#[0-9a-f]{6})', view.view().styleSheet()).group(1))
        self.assertLess(grid.lightness(), base.lightness() - 60)
        view.deleteLater()


class DrawButtonsIconTest(SettingsSandbox):
    """The chart of Draw, Stream and Export shows in a dark theme too: there in the light grey of the icons."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        AppDataAccess.initialize(write_csv_datasource_config())
        AccessHelper.da = AppDataAccess.get_data_access()

    @staticmethod
    def _colours(button):
        image = button.icon().pixmap(18, 18).toImage()
        return [image.pixelColor(x, y) for x in range(image.width()) for y in range(image.height())
                if image.pixelColor(x, y).alpha() > 200]

    def test_the_chart_of_draw_stream_and_export_follows_the_theme(self):
        win = MTMainWindow(Canvas(), AccessHelper.da, {"range": {"mode": MTGenericAccessMode.TIME_RANGE,
                                                                 "value": ["", ""]}},
                           app_version='test', data_sources=AccessHelper.da.get_connected_data_source_names(),
                           blueprint=mtBlueprintParser.DEFAULT_BLUEPRINT, impl='matplotlib')
        self.addCleanup(win.close)
        buttons = (win.drawBtn, win.streamBtn, win.exportBtn)

        def green(colour):
            return colour.green() > colour.red() + 40

        for button in buttons:
            self.assertTrue(any(green(c) for c in self._colours(button)), "its picture, in a light theme")
        apply_theme('Dark')
        QApplication.processEvents()  # the window hears of the new palette after the application
        for button in buttons:
            colours = self._colours(button)
            self.assertFalse(any(green(c) for c in colours), button.text())
            self.assertGreater(min(c.lightness() for c in colours), 150, "light on the dark buttons")
        apply_theme(THEME_NONE)
        QApplication.processEvents()
        for button in buttons:
            self.assertTrue(any(green(c) for c in self._colours(button)), "its picture again")


class ToolBarIconsThemeTest(SettingsSandbox):
    """The icons of the tool bar of the table and of the assistant follow a theme chosen with MINT open."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        AppDataAccess.initialize(write_csv_datasource_config())
        AccessHelper.da = AppDataAccess.get_data_access()

    @staticmethod
    def _lightness(icon):
        image = icon.pixmap(18, 18).toImage()
        return [image.pixelColor(x, y).lightness() for x in range(image.width()) for y in range(image.height())
                if image.pixelColor(x, y).alpha() > 200]

    def test_the_icons_are_drawn_again_in_the_colours_of_the_new_theme(self):
        env = {"MINT_ASSISTANT": "1", "MINT_ASSISTANT_MODEL": os.path.join(tempfile.gettempdir(), "missing.gguf")}
        with mock.patch.dict(os.environ, env):
            win = MTMainWindow(Canvas(), AccessHelper.da, {"range": {"mode": MTGenericAccessMode.TIME_RANGE,
                                                                     "value": ["", ""]}},
                               app_version='test', data_sources=AccessHelper.da.get_connected_data_source_names(),
                               blueprint=mtBlueprintParser.DEFAULT_BLUEPRINT, impl='matplotlib')
        self.addCleanup(win.close)
        bar = win.sigCfgWidget.tool_bar()
        icons = {'Open': bar.openAction.icon, 'Append': bar.appendAction.icon, 'Save': bar.saveAction.icon}
        if win.assistant is not None:
            icons.update({'AI Assistant button': win.assistant.toolbar_button.icon,
                          'AI Assistant in the View menu': win.assistant.toggle_action.icon,
                          'AI Assistant window': win.assistant.floating.windowIcon})

        for name, icon in icons.items():
            self.assertLess(max(self._lightness(icon())), 128, f"{name}: dark on the light buttons")
        apply_theme('Dark')
        QApplication.processEvents()
        for name, icon in icons.items():
            self.assertGreater(min(self._lightness(icon())), 150, f"{name}: light on the dark buttons")
        apply_theme(THEME_NONE)
        QApplication.processEvents()
        for name, icon in icons.items():
            self.assertLess(max(self._lightness(icon())), 128, f"{name}: dark again")


@unittest.skipIf(ChatPanel is None, "iplotWidgets has no chat panel")
class AssistantPanelThemeTest(SettingsSandbox):

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        AppDataAccess.initialize(write_csv_datasource_config())
        AccessHelper.da = AppDataAccess.get_data_access()

    def test_the_assistant_takes_the_colours_of_a_theme_chosen_while_it_is_open(self):
        # From Light to Dark, it stayed light under a light title: its own style sheet, set again while that of Light
        # coloured it, made those colours the ones Qt gave it back once Light was gone.
        win = MTMainWindow(Canvas(), AccessHelper.da, {"range": {"mode": MTGenericAccessMode.TIME_RANGE,
                                                                 "value": ["", ""]}},
                           app_version='test', data_sources=AccessHelper.da.get_connected_data_source_names(),
                           blueprint=mtBlueprintParser.DEFAULT_BLUEPRINT, impl='matplotlib')
        self.addCleanup(win.close)
        panel = AssistantController(win, AssistantConfig(enabled=True), ChatPanel).panel
        self.addCleanup(panel.deleteLater)
        panel.show()
        apply_theme('Light')
        apply_theme('Dark')
        QApplication.processEvents()
        self.assertTrue(is_dark(panel.palette()))
        self.assertGreater(panel._title.palette().color(QPalette.ColorRole.WindowText).lightness(), 128)


class UiScaleTest(SettingsSandbox):
    """The UI scale: Qt scales the whole window from the start of MINT, and a choice in the menu applies from the
    next one."""

    #: Screens as the X server of a session describes them (see x11_screen_metrics).
    REMOTE_4K = dict(available=True, device_pixel_ratio=1.0, logical_dpi=96.0, physical_dpi=99.98,
                     width_px=3840, height_px=2160, remote_markers=['NXDIR'])
    REMOTE_WIDE = dict(REMOTE_4K, width_px=3440, height_px=1440, remote_markers=['SSH_CONNECTION'])
    LOCAL_4K = dict(REMOTE_4K, physical_dpi=163.0, remote_markers=[])
    SCALED_DESKTOP = dict(REMOTE_4K, logical_dpi=192.0)

    def setUp(self):
        super().setUp()
        self._env = {name: os.environ.pop(name, None)
                     for name in ('QT_SCALE_FACTOR', 'QT_SCREEN_SCALE_FACTORS', 'QT_FONT_DPI', 'IPLOT_UI_SCALE')}

    def tearDown(self):
        for name, value in self._env.items():
            os.environ.pop(name, None)
            if value is not None:
                os.environ[name] = value
        super().tearDown()

    def _start(self, requested=None, screen=None):
        with mock.patch('mint.gui.mtAppearance.x11_screen_metrics', return_value=screen):
            return start_ui_scale(requested, QSettings())

    def _assert_nothing_scaled_again(self, base):
        # The window is scaled by Qt as a whole: the font and the text of the plots, scaled too, would be too large.
        restore_appearance()
        self.assertAlmostEqual(QApplication.font().pointSizeF(), base, places=3)
        self.assertEqual(DisplayScale.instance().apply('font_size', 8), 8)

    def test_a_chosen_percentage_scales_the_whole_window_from_the_start(self):
        base = QApplication.font().pointSizeF()
        QSettings().setValue(SCALE_KEY, '1.5')
        self.assertEqual(self._start(screen=self.REMOTE_4K), 1.5)
        self.assertEqual(os.environ.get('QT_SCALE_FACTOR'), '1.5')
        self._assert_nothing_scaled_again(base)

    def test_auto_scales_the_whole_window_of_a_remote_4k_desktop_by_two(self):
        base = QApplication.font().pointSizeF()
        self.assertEqual(self._start(screen=self.REMOTE_4K), 2.0)
        self.assertEqual(os.environ.get('QT_SCALE_FACTOR'), '2')
        self._assert_nothing_scaled_again(base)

    def test_auto_leaves_a_remote_wide_screen_1440_pixels_high_as_it_is(self):
        # A 27 to 34 inch screen: scaled by 1.5, as its width alone would say, MINT would look far larger than the
        # other windows.
        base = QApplication.font().pointSizeF()
        self.assertEqual(self._start(screen=self.REMOTE_WIDE), 1.0)
        self.assertNotIn('QT_SCALE_FACTOR', os.environ)
        self._assert_nothing_scaled_again(base)

    def test_auto_follows_the_pixel_density_of_a_local_screen(self):
        self.assertEqual(self._start(screen=self.LOCAL_4K), 1.75)
        self.assertEqual(os.environ.get('QT_SCALE_FACTOR'), '1.75')

    def test_auto_leaves_a_desktop_that_scales_to_it(self):
        self.assertEqual(self._start(screen=self.SCALED_DESKTOP), 1.0)
        self.assertNotIn('QT_SCALE_FACTOR', os.environ)

    def test_auto_where_the_system_scales_leaves_the_window_to_it_and_fits_the_plots(self):
        # Windows and macOS scale the window; MINT goes on fitting the text of the plots to the screen, as before.
        unscaled_4k = dict(self.LOCAL_4K)
        base = QApplication.font().pointSizeF()
        self.assertIsNone(self._start(screen=None))
        self.assertNotIn('QT_SCALE_FACTOR', os.environ)
        with mock.patch('iplotlib.core.display.collect_metrics', return_value=unscaled_4k):
            restore_appearance()
            self.assertEqual(DisplayScale.instance().factor(), 1.75)
        self.assertAlmostEqual(QApplication.font().pointSizeF(), base, places=3)

    def test_a_scale_the_session_sets_for_qt_wins(self):
        # A launcher script or a site profile stays in control.
        base = QApplication.font().pointSizeF()
        QSettings().setValue(SCALE_KEY, '1.5')
        os.environ['QT_SCALE_FACTOR'] = '2'
        self.assertEqual(self._start(screen=self.REMOTE_4K), 2.0)
        self.assertEqual(os.environ['QT_SCALE_FACTOR'], '2')
        self._assert_nothing_scaled_again(base)

    def test_iplot_ui_scale_wins_over_the_command_line_and_the_menu(self):
        QSettings().setValue(SCALE_KEY, '1.5')
        os.environ['IPLOT_UI_SCALE'] = '1.25'
        self.assertEqual(self._start('2.0', screen=self.REMOTE_4K), 1.25)
        self.assertEqual(os.environ.get('QT_SCALE_FACTOR'), '1.25')

    def test_the_command_line_wins_over_the_menu_for_this_run_only(self):
        QSettings().setValue(SCALE_KEY, '1.5')
        self.assertEqual(self._start('2.0', screen=self.REMOTE_WIDE), 2.0)
        self.assertEqual(QSettings().value(SCALE_KEY), '1.5')

    def test_off_scales_nothing(self):
        base = QApplication.font().pointSizeF()
        QSettings().setValue(SCALE_KEY, 'off')
        self.assertEqual(self._start(screen=self.REMOTE_4K), 1.0)
        self.assertNotIn('QT_SCALE_FACTOR', os.environ)
        self._assert_nothing_scaled_again(base)

    def test_an_unknown_choice_is_auto(self):
        # A stale or hand-edited settings value must not stop MINT starting.
        QSettings().setValue(SCALE_KEY, 'mostly')
        self.assertEqual(self._start(screen=self.REMOTE_4K), 2.0)

    def test_the_factor_kept_for_the_next_start_before_1_6_0_is_removed(self):
        QSettings().setValue(QT_SCALE_KEY, '2')
        self._start(screen=self.REMOTE_WIDE)
        self.assertFalse(QSettings().contains(QT_SCALE_KEY))
        self.assertNotIn('QT_SCALE_FACTOR', os.environ)

    def test_a_choice_in_the_menu_applies_from_the_next_start(self):
        QSettings().setValue(SCALE_KEY, '1.5')
        self._start(screen=self.REMOTE_4K)
        restore_appearance()
        font = QApplication.font().pointSizeF()
        note = choose_ui_scale('2.0')
        self.assertIn('200%', note)
        self.assertIn('next time', note)
        self.assertEqual(QSettings().value(SCALE_KEY), '2.0')
        self.assertAlmostEqual(QApplication.font().pointSizeF(), font, places=3)
        self.assertEqual(DisplayScale.instance().apply('font_size', 8), 8)
        self.assertEqual(choose_ui_scale('1.5'), '')

    def test_the_menu_tells_the_main_window_when_its_choice_applies(self):
        self._start(screen=self.REMOTE_4K)
        window = QMainWindow()
        menu = MTAppearanceMenu(window.menuBar())
        next(a for a in self._scale_actions(menu) if a.text() == '150%').trigger()
        self.assertIn('150%', window.statusBar().currentMessage())
        self.assertEqual(QSettings().value(SCALE_KEY), '1.5')
        window.deleteLater()

    def test_the_scale_is_read_from_the_settings_the_application_writes(self):
        # Before the QApplication exists QSettings() can't name them. Read in another format they are never found:
        # an INI file on Windows, where the application writes the registry, and MINT.ini on Linux, where it writes
        # MINT.conf.
        app = QApplication.instance()
        names = app.organizationName(), app.applicationName()
        previous = QSettings.defaultFormat()
        QSettings.setDefaultFormat(QSettings.Format.NativeFormat)
        app.setOrganizationName(ORGANIZATION)
        app.setApplicationName(APPLICATION)
        try:
            self.assertEqual(application_settings().fileName(), QSettings().fileName())
        finally:
            QSettings.setDefaultFormat(previous)
            app.setOrganizationName(names[0])
            app.setApplicationName(names[1])

    def test_without_a_start_a_percentage_scales_the_plots_and_the_font(self):
        # As before, where MINT was not started by create_app.
        base = base_font_pt()
        QSettings().setValue(SCALE_KEY, '2.0')
        restore_appearance()
        self.assertAlmostEqual(QApplication.font().pointSizeF(), base * 2.0, places=3)
        self.assertEqual(DisplayScale.instance().apply('font_size', 8), 16)
        restore_appearance()
        self.assertAlmostEqual(QApplication.font().pointSizeF(), base * 2.0, places=3)

    def test_widgets_with_their_own_style_sheet_follow_the_scale(self):
        # Such a widget keeps the font it was polished with unless its sheet
        # is re-applied; the signals table and the console are styled this way.
        from PySide6.QtWidgets import QLabel
        label = QLabel('styled')
        label.setStyleSheet('QLabel { color: red; }')
        label.ensurePolished()
        QSettings().setValue(SCALE_KEY, '2.0')
        restore_appearance()
        self.assertAlmostEqual(label.font().pointSizeF(), base_font_pt() * 2.0, places=3)

    def test_theme_change_keeps_the_scaled_font(self):
        # Installing a style sheet can reset the application font.
        QSettings().setValue(SCALE_KEY, '2.0')
        restore_appearance()
        scaled = QApplication.font().pointSizeF()
        apply_theme('Light')
        self.assertAlmostEqual(QApplication.font().pointSizeF(), scaled, places=3)
        apply_theme('Dark')
        self.assertAlmostEqual(QApplication.font().pointSizeF(), scaled, places=3)

    def test_unknown_persisted_scale_falls_back_to_auto(self):
        QSettings().setValue(SCALE_KEY, 'mostly')
        restore_appearance()
        self.assertEqual(DisplayScale.instance().mode, 'auto')

    def test_nothing_persisted_means_auto_and_an_untouched_font_on_a_plain_screen(self):
        # The test screen reports no high DPI, so the automatic mode must
        # resolve to 1.0 and leave the application font exactly as it was.
        base = QApplication.font().pointSizeF()
        restore_appearance()
        self.assertEqual(DisplayScale.instance().mode, 'auto')
        self.assertEqual(DisplayScale.instance().factor(), 1.0)
        self.assertAlmostEqual(QApplication.font().pointSizeF(), base, places=3)
        menu = MTAppearanceMenu()
        checked = [a.text() for a in self._scale_actions(menu) if a.isChecked()]
        self.assertEqual(checked, ['Auto'])

    def test_menu_reflects_the_persisted_scale(self):
        choose_ui_scale('1.5')
        menu = MTAppearanceMenu()
        checked = [a.text() for a in self._scale_actions(menu) if a.isChecked()]
        self.assertEqual(checked, ['150%'])


class X11ScreenTest(unittest.TestCase):
    """What the X server tells of the screen before Qt starts (see x11_screen_metrics)."""

    def test_xft_dpi_is_read_from_the_resources_of_the_session(self):
        self.assertEqual(xft_dpi("Xft.antialias:\t1\nXft.dpi:\t192\nXft.hinting:\t1\n"), 192.0)
        self.assertEqual(xft_dpi("Xft.antialias:\t1\n"), 0.0)
        self.assertEqual(xft_dpi(""), 0.0)

    def test_nothing_is_asked_where_qt_does_not_draw_on_x11(self):
        with mock.patch.dict(os.environ, {'QT_QPA_PLATFORM': 'offscreen', 'DISPLAY': ':0'}), \
                mock.patch('mint.gui.mtAppearance.ask_x_server') as ask:
            self.assertIsNone(x11_screen_metrics())
        with mock.patch.dict(os.environ, {'QT_QPA_PLATFORM': '', 'DISPLAY': ':0'}), \
                mock.patch('mint.gui.mtAppearance.sys.platform', 'win32'), \
                mock.patch('mint.gui.mtAppearance.ask_x_server') as ask:
            self.assertIsNone(x11_screen_metrics())
        ask.assert_not_called()

    def test_an_x_server_that_does_not_answer_leaves_the_scale_to_the_plots(self):
        with mock.patch.dict(os.environ, {'QT_QPA_PLATFORM': 'xcb', 'DISPLAY': ':0'}), \
                mock.patch('mint.gui.mtAppearance.sys.platform', 'linux'), \
                mock.patch('mint.gui.mtAppearance.ask_x_server', side_effect=OSError('no X')):
            self.assertIsNone(x11_screen_metrics())

    def test_the_screen_and_the_resources_of_the_x_server_are_read_as_qt_would(self):
        with mock.patch.dict(os.environ, {'QT_QPA_PLATFORM': 'xcb', 'DISPLAY': ':7', 'NXDIR': '/usr/NX'}), \
                mock.patch('mint.gui.mtAppearance.sys.platform', 'linux'), \
                mock.patch('mint.gui.mtAppearance.ask_x_server', return_value=(3840, 2160, 975, "Xft.dpi:\t96\n")):
            metrics = x11_screen_metrics()
        self.assertEqual((metrics['width_px'], metrics['height_px'], metrics['logical_dpi']), (3840, 2160, 96.0))
        self.assertAlmostEqual(metrics['physical_dpi'], 100.0, places=0)
        self.assertIn('NXDIR', metrics['remote_markers'])

    @unittest.skipUnless(sys.platform.startswith('linux') and os.environ.get('DISPLAY'), "needs an X server")
    def test_the_x_server_tells_the_size_of_its_screen(self):
        width, height, width_mm, resources = ask_x_server(os.environ['DISPLAY'])
        self.assertGreater(width, 0)
        self.assertGreater(height, 0)
        self.assertGreaterEqual(width_mm, 0)
        self.assertIsInstance(resources, str)


if __name__ == "__main__":
    unittest.main()
