"""Regression tests for issue #296: statistics table refreshes when moving a slider.

When a PlotXYWithSlider is drawn and the statistics window is left open,
moving the slider must update the statistics table automatically on both the
matplotlib and pyqtgraph backends (including shared-axis slider sync and
matplotlib mouse clicks on the slider axes).
"""

import unittest
from unittest.mock import patch

import pandas as pd
from matplotlib.backend_bases import MouseEvent

from iplotDataAccess.appDataAccess import AppDataAccess
from iplotlib.core.canvas import Canvas
from iplotlib.interface.iplotSignalAdapter import AccessHelper
from mint.gui.mtMainWindow import MTMainWindow
from mint.models.accessModes.mtGeneric import MTGenericAccessMode
from mint.models.utils import mtBlueprintParser
from mint.tests.fixtures import write_csv_datasource_config
from mint.tests.qAppSingleton import ensure_qapp

PULSE_ID = 'ITER:MCTB-TEST/111'
ROWS_EXPR = 'np.outer(np.arange(1, 5), ${self}.data)'


def _read_row(table, row: int = 0) -> dict:
    return {
        table.horizontalHeaderItem(col).text(): table.item(row, col).text()
        for col in range(table.columnCount())
        if table.item(row, col) is not None
    }


def _move_slider(plot, impl: str, value: int) -> None:
    if impl == 'matplotlib':
        plot.slider.set_val(value)
    else:
        plot.slider.setValue(value)


class StatisticsSliderRefreshTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = ensure_qapp()
        cls.cfg_path = write_csv_datasource_config()
        AppDataAccess.initialize(cls.cfg_path)
        AccessHelper.da = AppDataAccess.get_data_access()

    def _build_slider_window(self, impl: str, shared: bool = False) -> MTMainWindow:
        canvas = Canvas(shared_x_axis=shared)
        data_sources = AccessHelper.da.get_connected_data_source_names()
        win = MTMainWindow(
            canvas,
            AccessHelper.da,
            {"range": {}},
            app_version='test',
            data_sources=data_sources,
            blueprint=mtBlueprintParser.DEFAULT_BLUEPRINT,
            impl=impl,
        )
        win.dataRangeSelector.import_dict({
            'mode': MTGenericAccessMode.PULSE_NUMBER,
            'pulse_nb': [PULSE_ID],
            'base': 'Second(s)',
            't_start': '-5',
            't_end': '4',
        })
        x_expr = f'np.arange(np.shape({ROWS_EXPR})[-1])'
        if shared:
            df = pd.DataFrame({
                'DS': ['csv', 'csv'],
                'Variable': ['MAG-MCTB-F1:VAR1', 'MAG-MCTB-F1:VAR2'],
                'Stack': ['1', '2'],
                'x': [x_expr, x_expr],
                'y': [ROWS_EXPR, ROWS_EXPR],
                'z': ['${self}.time[:4]', '${self}.time[:4]'],
                'Plot type': ['PlotXYWithSlider', 'PlotXYWithSlider'],
            })
        else:
            df = pd.DataFrame({
                'DS': ['csv'],
                'Variable': ['MAG-MCTB-F1:VAR1'],
                'Stack': ['1'],
                'x': [x_expr],
                'y': [ROWS_EXPR],
                'z': ['${self}.time[:4]'],
                'Plot type': ['PlotXYWithSlider'],
            })
        win.sigCfgWidget.model.set_dataframe(df)
        win.draw_clicked()
        self.app.processEvents()
        return win

    def _assert_slider_refreshes_open_stats(self, impl: str) -> None:
        win = self._build_slider_window(impl)
        try:
            win.show_stats()
            self.app.processEvents()
            plot = win.canvas.plots[0][0]
            table = win.qtcanvas._stats_table.table

            initial = _read_row(table)
            self.assertEqual(initial['Max'], '14')
            self.assertEqual(initial['Last Time'], '0')

            _move_slider(plot, impl, 2)
            self.app.processEvents()
            at_2 = _read_row(table)
            self.assertEqual(at_2['Max'], '42')
            self.assertEqual(at_2['Last Time'], '-3')

            _move_slider(plot, impl, 1)
            self.app.processEvents()
            at_1 = _read_row(table)
            self.assertEqual(at_1['Max'], '28')
            self.assertEqual(at_1['Last Time'], '-4')

            _move_slider(plot, impl, 0)
            self.app.processEvents()
            back_at_0 = _read_row(table)
            self.assertEqual(back_at_0['Max'], '14')
            self.assertEqual(back_at_0['Last Time'], '0')
        finally:
            win.qtcanvas._stats_table.close()
            win.close()

    def test_slider_refreshes_open_stats_matplotlib(self):
        self._assert_slider_refreshes_open_stats('matplotlib')

    def test_slider_refreshes_open_stats_pyqtgraph(self):
        self._assert_slider_refreshes_open_stats('pyqt')

    def test_matplotlib_slider_click_refreshes_stats_after_update(self):
        win = self._build_slider_window('matplotlib')
        try:
            win.show_stats()
            self.app.processEvents()
            plot = win.canvas.plots[0][0]
            table = win.qtcanvas._stats_table.table

            fig = win.qtcanvas._parser.figure
            fig.canvas.draw()
            ax = plot.slider.ax
            disp_x, disp_y = ax.transData.transform((2.0, 0.5))
            event = MouseEvent('button_press_event', fig.canvas, disp_x, disp_y, button=1)
            event.inaxes = ax
            event.xdata = 2.0
            event.ydata = 0.5
            fig.canvas.callbacks.process('button_press_event', event)
            self.app.processEvents()

            row = _read_row(table)
            self.assertEqual(plot.slider_last_val, 2)
            self.assertEqual(row['Max'], '42')
            self.assertEqual(row['Last Time'], '-3')
        finally:
            win.qtcanvas._stats_table.close()
            win.close()

    def test_shared_sliders_refresh_stats_once_for_both_plots(self):
        for impl in ('matplotlib', 'pyqt'):
            with self.subTest(impl=impl):
                win = self._build_slider_window(impl, shared=True)
                try:
                    win.show_stats()
                    self.app.processEvents()
                    first_plot = win.canvas.plots[0][0]
                    table = win.qtcanvas._stats_table.table
                    self.assertEqual(table.rowCount(), 2)

                    with patch.object(win.qtcanvas, 'stats', wraps=win.qtcanvas.stats) as spy:
                        _move_slider(first_plot, impl, 2)
                        self.app.processEvents()

                    self.assertEqual(spy.call_count, 1)
                    self.assertEqual(_read_row(table, 0)['Last Time'], '-3')
                    self.assertEqual(_read_row(table, 1)['Last Time'], '-3')
                finally:
                    win.qtcanvas._stats_table.close()
                    win.close()


if __name__ == '__main__':
    unittest.main()
