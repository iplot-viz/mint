"""Moving and resizing plots on the canvas moves their rows in the table: the Stack of each row follows its plot and
Row span and Col span follow its size. Undo takes the rows back with the plots, a Draw draws the plots where they
went with the preferences each had, and moving a plot reads no data. The place of rows that drew no plot is kept for
them: it moves as a plot does, and no plot moves or grows over it.

Laying the plots out on a grid moves the rows the same way, the rows of the plots joined in the last cell taking its
stacks, and the grid keeps its empty cells through a Draw and in the workspace. Variables dragged from the variable
search and dropped on the canvas go to the table in the plot, the stack or the empty cell they were dropped on."""

import json
import tempfile
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pandas as pd
from PySide6.QtCore import QEvent, QMimeData, QPoint, QPointF, QSettings, Qt
from PySide6.QtGui import QDragEnterEvent, QDragMoveEvent, QDropEvent, QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QAbstractItemView, QApplication, QMenu
from iplotDataAccess.appDataAccess import AppDataAccess
from iplotlib.core.canvas import Canvas
from iplotlib.core.drop_info import DropInfo
from iplotlib.interface.iplotSignalAdapter import AccessHelper
from iplotlib.qt.gui.iplotQtCanvas import IplotQtCanvas
from mint.gui.mtMainWindow import MTMainWindow, _stack_place, apply_remembered_layout
from mint.models.accessModes.mtGeneric import MTGenericAccessMode
from mint.models.mtSignalsModel import MAX_SPAN
from mint.models.utils import mtBlueprintParser
from mint.tests.fixtures import SettingsInTempDir, write_csv_datasource_config
from mint.tests.qAppSingleton import ensure_qapp

try:
    from iplotlib.core import layout
    from iplotlib.qt.gui.iplotQtArrangement import HANDLE
except ImportError:
    layout = HANDLE = None

PULSE_ID = 'ITER:MCTB-TEST/111'
VARS = ['MAG-MCTB-F1:VAR1', 'MAG-MCTB-F1:VAR2', 'MAG-MCTB-F1:VAR3', 'MAG-MCTB-F1:VAR4', 'MAG-MCTB-F1:VAR5']
# A variable the data source does not have: its row draws no plot.
UNREAD = 'MAG-MCTB-F1:NONE'


def _table(win) -> list:
    df = win.sigCfgWidget.model.get_dataframe()
    return [(variable, stack, row_span, col_span) for variable, stack, row_span, col_span
            in zip(df['Variable'], df['Stack'], df['Row span'], df['Col span']) if variable]


def _set_cell(win, row: int, column: str, value: str):
    model = win.sigCfgWidget.model
    model.setData(model.createIndex(row, model.get_dataframe().columns.get_loc(column)), value,
                  Qt.ItemDataRole.EditRole)


def _overlapping(canvas) -> list:
    slots = [slot for _, slot in layout.slots_of(canvas)]
    return [(a, b) for i, a in enumerate(slots) for b in slots[i + 1:] if a.overlaps(b)]


def _plot_with(win, variable):
    signal, plot = win._find_signal_in_canvas(next(
        uid for uid, name in zip(win.sigCfgWidget.model.get_dataframe()['uid'],
                                 win.sigCfgWidget.model.get_dataframe()['Variable']) if name == variable))
    return plot


@contextmanager
def _dragging(win, variables: list, types: dict = None):
    """The variable search with these variables of the CSV data source selected, as a drag from it takes them, of the
    data types given by name."""
    browser = win.sigCfgWidget.selectVarDialog
    items = [SimpleNamespace(has_child=lambda: False, get_table_variable_str=lambda name=name: name,
                             data_type=(types or {}).get(name, '')) for name in variables]
    indexes = [SimpleNamespace(internalPointer=lambda item=item: item) for item in items]
    with patch.object(browser.tree, 'selectedIndexes', return_value=indexes), \
            patch.object(browser, 'get_current_source', return_value=SimpleNamespace(name='csv')):
        yield


def _drawn_window(test: unittest.TestCase, stacks: list, impl: str = 'matplotlib', spans: dict = None,
                  variables: list = None) -> MTMainWindow:
    """A window that drew one row of the table for each Stack given, of VAR1 for the first one and so on, or of the
    variables given."""
    win = MTMainWindow(Canvas(), AccessHelper.da, {"range": {}}, app_version='test',
                       data_sources=AccessHelper.da.get_connected_data_source_names(),
                       blueprint=mtBlueprintParser.DEFAULT_BLUEPRINT, impl=impl)
    test.addCleanup(win.close)
    win.dataRangeSelector.import_dict({'mode': MTGenericAccessMode.PULSE_NUMBER, 'pulse_nb': [PULSE_ID],
                                       'base': 'Second(s)', 't_start': '-5', 't_end': '4'})
    rows = {'DS': ['csv'] * len(stacks), 'Variable': variables or VARS[:len(stacks)], 'Stack': stacks,
            'Plot type': ['PlotXY'] * len(stacks)}
    rows.update(spans or {})
    win.sigCfgWidget.model.set_dataframe(pd.DataFrame(rows))
    win.draw_clicked()
    return win


def _drop(widget, point):
    """A drag from elsewhere that comes over the widget and drops at the point, in its coordinates."""
    mime = QMimeData()
    mime.setText('variable')
    args = (Qt.DropAction.CopyAction, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    for event in (QDragEnterEvent(point, *args), QDragMoveEvent(point, *args), QDropEvent(QPointF(point), *args)):
        QApplication.sendEvent(widget, event)


@unittest.skipUnless(layout is not None and hasattr(IplotQtCanvas, 'plotsArranged'),
                     "the installed iplotlib does not move plots")
class ArrangePlotsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = ensure_qapp()
        write_csv_datasource_config()
        AppDataAccess.initialize()
        AccessHelper.da = AppDataAccess.get_data_access()

    def setUp(self):
        self._pool = AccessHelper.pool
        self.addCleanup(setattr, AccessHelper, 'pool', self._pool)
        AccessHelper.pool = None

    def _window(self, stacks: list, impl: str = 'matplotlib', spans: dict = None, variables: list = None) \
            -> MTMainWindow:
        return _drawn_window(self, stacks, impl, spans, variables)

    def _arrange(self, win, arrangement, name='Move plot'):
        win.canvasStack.currentWidget()._apply_arrangement(name, arrangement)
        self.app.processEvents()

    def test_the_rows_of_a_plot_moved_up_its_column_take_its_new_place(self):
        win = self._window(['1', '2', '3', '3.1.2'])

        self._arrange(win, layout.moved(win.canvas, _plot_with(win, VARS[2]), 0, 0))

        self.assertEqual([stack for _, stack, _, _ in _table(win)], ['2', '3', '1', '1.1.2'])

    def test_a_plot_moved_with_the_mouse_moves_its_rows(self):
        for impl in ('matplotlib', 'pyqt'):
            with self.subTest(impl):
                win = self._window(['1.1', '2.1', '3.1'], impl=impl)
                win.resize(1200, 900)
                win.show()
                self.app.processEvents()
                qt_canvas = win.canvasStack.currentWidget()
                qt_canvas.set_mouse_mode(Canvas.MOUSE_MODE_SELECT)
                self.app.processEvents()
                widget = qt_canvas._arranger._widget
                rows, cols = qt_canvas._grid_bounds()
                x = cols[0] + (cols[1] - cols[0]) * 0.15

                def at(y):
                    return widget.mapFrom(qt_canvas, QPoint(round(x), round(y)))
                start, end = at(rows[2] + (rows[3] - rows[2]) * 0.2), at(rows[0] + (rows[1] - rows[0]) * 0.2)
                QTest.mousePress(widget, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, start)
                for step in range(1, 9):
                    QTest.mouseMove(widget, start + (end - start) * (step / 8))
                    self.app.processEvents()
                QTest.mouseRelease(widget, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, end)
                self.app.processEvents()

                self.assertEqual([stack for _, stack, _, _ in _table(win)], ['2.1', '3.1', '1.1'])

    def test_the_rows_of_a_resized_plot_take_its_span_and_those_below_move_down(self):
        win = self._window(['1', '2', '2.1.2', '3'])

        self._arrange(win, layout.resized(win.canvas, _plot_with(win, VARS[1]), 2, 1), 'Resize plot')

        self.assertEqual(_table(win), [(VARS[0], '1', '', ''), (VARS[1], '2', '2', ''), (VARS[2], '2.1.2', '2', ''),
                                       (VARS[3], '4', '', '')])

    def test_taking_the_row_span_off_a_plot_the_mouse_made_taller_brings_the_plots_below_back_up(self):
        win = self._window(['1', '2', '3', '4'])
        self._arrange(win, layout.resized(win.canvas, _plot_with(win, VARS[1]), 3, 1), 'Resize plot')
        self.assertEqual([stack for _, stack, _, _ in _table(win)], ['1', '2', '5', '6'])

        _set_cell(win, 1, 'Row span', '')
        win.draw_clicked()

        self.assertEqual(_table(win), [(VARS[0], '1', '', ''), (VARS[1], '2', '', ''), (VARS[2], '3', '', ''),
                                       (VARS[3], '4', '', '')])
        self.assertEqual(layout.grid_size(win.canvas), (4, 1))

    def test_a_lower_row_span_in_the_table_moves_the_plots_below_up_by_the_rows_it_frees(self):
        win = self._window(['1', '2', '6'], spans={'Row span': ['', '4', ''], 'Col span': ['', '', '']})

        _set_cell(win, 1, 'Row span', '2')

        self.assertEqual(_table(win), [(VARS[0], '1', '', ''), (VARS[1], '2', '2', ''), (VARS[2], '4', '', '')])

    def test_a_higher_row_span_in_the_table_moves_the_plots_below_down_rather_than_under_it(self):
        win = self._window(['1', '2', '3'])

        _set_cell(win, 0, 'Row span', '2')
        win.draw_clicked()

        self.assertEqual(_table(win), [(VARS[0], '1', '2', ''), (VARS[1], '3', '', ''), (VARS[2], '4', '', '')])
        self.assertEqual(_overlapping(win.canvas), [])

    def test_the_span_written_in_one_row_of_a_plot_is_that_of_all_its_rows(self):
        win = self._window(['1', '1.1.2', '4'], spans={'Row span': ['3', '3', ''], 'Col span': ['', '', '']})

        _set_cell(win, 0, 'Row span', '')

        self.assertEqual(_table(win), [(VARS[0], '1', '', ''), (VARS[1], '1.1.2', '', ''), (VARS[2], '2', '', '')])

    def test_a_wider_col_span_in_the_table_takes_the_empty_cells_beside_its_plot(self):
        win = self._window(['1.1', '2.1', '1.2'])

        _set_cell(win, 1, 'Col span', '2')
        win.draw_clicked()

        self.assertEqual(_table(win), [(VARS[0], '1.1', '', ''), (VARS[1], '2.1', '', '2'), (VARS[2], '1.2', '', '')])
        self.assertEqual(_overlapping(win.canvas), [])

    def test_a_span_the_table_refuses_moves_no_other_row(self):
        win = self._window(['1', '2', '3'])

        for value in (str(MAX_SPAN + 1), 'two', ''):
            _set_cell(win, 0, 'Row span', value)

            self.assertEqual([stack for _, stack, _, _ in _table(win)], ['1', '2', '3'])

    def test_a_row_that_comes_with_a_span_or_an_edit_that_leaves_it_as_it_was_moves_no_plot(self):
        win = self._window(['1', '1', '3'], spans={'Row span': ['2', '', ''], 'Col span': ['', '', '']})
        uid = win.sigCfgWidget.model.get_dataframe()['uid'].iloc[1]
        signal, _ = win._find_signal_in_canvas(uid)

        # The Distance tool duplicates the signal of VAR2 into a new row, which takes the empty span of its row.
        win._on_signal_shift_requested(uid, signal.name, 'csv', getattr(signal, 'pulse_nb', None), 1.0, 0.5, True)
        self.app.processEvents()
        _set_cell(win, 1, 'Row span', '')

        rows = {variable: (stack, row_span) for variable, stack, row_span, _ in _table(win)}
        self.assertEqual((rows[VARS[0]], rows[VARS[2]]), (('1', '2'), ('3', '')))
        win.draw_clicked()
        self.assertEqual(layout.grid_size(win.canvas), (3, 1))

    def test_a_draw_remembers_the_places_of_the_table_once_and_not_for_each_row(self):
        win = self._window([str(row) for row in range(1, 31)], variables=[VARS[row % 3] for row in range(30)])

        with patch.object(MTMainWindow, '_remember_places', autospec=True,
                          side_effect=MTMainWindow._remember_places) as remember:
            win.draw_clicked()

        # A few times, whatever the size of the table: not once for each of its 30 rows.
        self.assertLess(remember.call_count, 10)

    def test_the_canvas_makes_no_plot_bigger_than_the_table_accepts(self):
        win = self._window(['1', '2'])

        self.assertEqual(win.canvasStack.currentWidget().max_span(), MAX_SPAN)

    def test_plots_that_trade_places_trade_their_spans(self):
        win = self._window(['1.1', '1.2', '2.2'], spans={'Row span': ['2', '', ''], 'Col span': ['', '', '']})

        self._arrange(win, layout.moved(win.canvas, _plot_with(win, VARS[0]), 0, 1))

        self.assertEqual(_table(win), [(VARS[0], '1.2', '', ''), (VARS[1], '1.1', '2', ''), (VARS[2], '2.2', '', '')])

    def test_undo_takes_the_rows_back(self):
        win = self._window(['1', '2', '3'])
        before = _table(win)
        self._arrange(win, layout.resized(win.canvas, _plot_with(win, VARS[0]), 2, 1), 'Resize plot')

        win.undo()
        self.app.processEvents()

        self.assertEqual(_table(win), before)

    def test_a_draw_draws_the_plots_where_they_went_with_the_preferences_each_had(self):
        win = self._window(['1', '2', '3'])
        _plot_with(win, VARS[2]).plot_title = 'third'
        self._arrange(win, layout.moved(win.canvas, _plot_with(win, VARS[2]), 0, 0))

        win.draw_clicked()

        self.assertEqual([plot.plot_title for plot in win.canvas.plots[0]], ['third', None, None])
        self.assertIs(win.canvas.plots[0][0], _plot_with(win, VARS[2]))

    def _append(self, win, variable: str, stack: str):
        """A row added to the table after the last Draw, which draws nothing until the next one."""
        win.sigCfgWidget.model.append_dataframe(pd.DataFrame({'DS': ['csv'], 'Variable': [variable], 'Stack': [stack],
                                                              'Plot type': ['PlotXY']}))

    def test_a_row_whose_data_cannot_be_read_draws_an_empty_plot_with_its_name_that_moves_as_the_others_do(self):
        win = self._window(['1', '2', '3'], variables=[VARS[0], UNREAD, VARS[2]])
        empty = win.canvas.plots[0][1]
        self.assertEqual([[(signal.name, len(signal.get_data()[0])) for signal in signals]
                          for signals in empty.signals.values()], [[(UNREAD, 0)]])

        self._arrange(win, layout.moved(win.canvas, _plot_with(win, VARS[2]), 1, 0, reserved=win.reserved_slots()))

        self.assertEqual([stack for _, stack, _, _ in _table(win)], ['1', '3', '2'])

    def test_the_rows_of_a_cell_not_drawn_yet_move_with_it(self):
        win = self._window(['1', '3'])
        self._append(win, VARS[2], '2')
        self.assertIsNone(win.canvas.plots[0][1])

        self._arrange(win, layout.moved(win.canvas, _plot_with(win, VARS[1]), 1, 0, reserved=win.reserved_slots()))

        self.assertEqual([stack for _, stack, _, _ in _table(win)], ['1', '2', '3'])

    def test_a_plot_dropped_on_the_place_of_rows_not_drawn_yet_trades_places_with_them(self):
        win = self._window(['1.1', '2.1', '1.2'])
        self._append(win, VARS[3], '2.2')

        self._arrange(win, layout.moved(win.canvas, _plot_with(win, VARS[0]), 1, 1, reserved=win.reserved_slots()))

        self.assertEqual([stack for _, stack, _, _ in _table(win)], ['2.2', '2.1', '1.2', '1.1'])
        win.draw_clicked()
        self.assertEqual(_overlapping(win.canvas), [])
        self.assertIs(win.canvas.plots[0][0], _plot_with(win, VARS[3]))

    def test_a_plot_resized_by_its_left_corner_takes_the_empty_cell_on_its_left_with_its_rows(self):
        for impl in ('matplotlib', 'pyqt'):
            with self.subTest(impl):
                win = self._window(['1.2', '2.1', '2.2'], impl=impl)
                before = _table(win)
                win.resize(1200, 900)
                win.show()
                self.app.processEvents()
                qt_canvas = win.canvasStack.currentWidget()
                qt_canvas.set_mouse_mode(Canvas.MOUSE_MODE_SELECT)
                self.app.processEvents()
                widget = qt_canvas._arranger._widget
                rows, cols = qt_canvas._grid_bounds()

                def at(x, y):
                    return widget.mapFrom(qt_canvas, QPoint(round(x), round(y)))
                # From the bottom left resize handle of the plot of VAR1 to the empty cell on its left.
                start = at(cols[1] + HANDLE.px() / 2, rows[1] - HANDLE.px() / 2)
                end = at(cols[0] + (cols[1] - cols[0]) * 0.3, rows[1] - HANDLE.px() / 2)
                QTest.mouseMove(widget, start)
                QTest.mousePress(widget, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, start)
                for step in range(1, 9):
                    QTest.mouseMove(widget, start + (end - start) * (step / 8))
                    self.app.processEvents()
                QTest.mouseRelease(widget, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, end)
                self.app.processEvents()

                self.assertEqual(_table(win), [(VARS[0], '1.1', '', '2'), (VARS[1], '2.1', '', ''),
                                               (VARS[2], '2.2', '', '')])
                win.undo()
                self.app.processEvents()
                self.assertEqual(_table(win), before)

    def test_a_plot_of_a_column_narrowed_by_a_side_takes_half_of_it_and_the_others_both_halves(self):
        for impl in ('matplotlib', 'pyqt'):
            with self.subTest(impl):
                win = self._window(['1', '2', '3'], impl=impl)
                before = _table(win)
                win.resize(1200, 900)
                win.show()
                self.app.processEvents()
                qt_canvas = win.canvasStack.currentWidget()
                qt_canvas.set_mouse_mode(Canvas.MOUSE_MODE_SELECT)
                self.app.processEvents()
                widget = qt_canvas._arranger._widget
                rows, cols = qt_canvas._grid_bounds()

                def at(x, y):
                    return widget.mapFrom(qt_canvas, QPoint(round(x), round(y)))
                # From the bottom left resize handle of the plot of VAR2 to two thirds of the way across.
                start = at(cols[0] + HANDLE.px() / 2, rows[2] - HANDLE.px() / 2)
                end = at(cols[0] + (cols[1] - cols[0]) * 2 / 3, rows[2] - HANDLE.px() / 2)
                QTest.mouseMove(widget, start)
                QTest.mousePress(widget, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, start)
                for step in range(1, 9):
                    QTest.mouseMove(widget, start + (end - start) * (step / 8))
                    self.app.processEvents()
                QTest.mouseRelease(widget, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, end)
                self.app.processEvents()

                split = [(VARS[0], '1', '', '2'), (VARS[1], '2.2', '', ''), (VARS[2], '3', '', '2')]
                self.assertEqual(_table(win), split)
                win.undo()
                self.app.processEvents()
                self.assertEqual(_table(win), before)
                win.redo()
                self.app.processEvents()
                win.draw_clicked()
                self.assertEqual(_table(win), split)
                self.assertEqual(sorted((slot.row, slot.col, slot.col_span) for _, slot in layout.slots_of(win.canvas)),
                                 [(0, 0, 2), (1, 1, 1), (2, 0, 2)])

    def test_the_rows_not_drawn_yet_stay_when_the_only_plot_cannot_take_its_left_half(self):
        for impl in ('matplotlib', 'pyqt'):
            with self.subTest(impl):
                win = self._window(['2'], impl=impl, variables=[VARS[1]])
                self._append(win, VARS[0], '1')
                before = _table(win)
                win.resize(1200, 900)
                win.show()
                self.app.processEvents()
                qt_canvas = win.canvasStack.currentWidget()
                qt_canvas.set_mouse_mode(Canvas.MOUSE_MODE_SELECT)
                self.app.processEvents()
                widget = qt_canvas._arranger._widget
                rows, cols = qt_canvas._grid_bounds()

                def at(x, y):
                    return widget.mapFrom(qt_canvas, QPoint(round(x), round(y)))
                # From the bottom right resize handle of the plot of VAR2 to a third of the way across: no plot would
                # keep the right half.
                start = at(cols[1] - HANDLE.px() / 2, rows[2] - HANDLE.px() / 2)
                end = at(cols[0] + (cols[1] - cols[0]) / 3, rows[2] - HANDLE.px() / 2)
                QTest.mouseMove(widget, start)
                QTest.mousePress(widget, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, start)
                for step in range(1, 9):
                    QTest.mouseMove(widget, start + (end - start) * (step / 8))
                    self.app.processEvents()
                QTest.mouseRelease(widget, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, end)
                self.app.processEvents()

                self.assertEqual(_table(win), before)

    def test_a_plot_does_not_grow_over_the_place_of_rows_not_drawn_yet(self):
        for impl in ('matplotlib', 'pyqt'):
            with self.subTest(impl):
                win = self._window(['1.1', '2.1', '1.2'], impl=impl)
                self._append(win, VARS[3], '2.2')
                win.resize(1200, 900)
                win.show()
                self.app.processEvents()
                qt_canvas = win.canvasStack.currentWidget()
                qt_canvas.set_mouse_mode(Canvas.MOUSE_MODE_SELECT)
                self.app.processEvents()
                widget = qt_canvas._arranger._widget
                rows, cols = qt_canvas._grid_bounds()

                def at(x, y):
                    return widget.mapFrom(qt_canvas, QPoint(round(x), round(y)))
                # From the resize handle of the plot of VAR2 to the empty cell on its right.
                start = at(cols[1] - HANDLE.px() / 2, rows[2] - HANDLE.px() / 2)
                end = at(cols[1] + (cols[2] - cols[1]) * 0.6, rows[1] + (rows[2] - rows[1]) * 0.6)
                QTest.mousePress(widget, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, start)
                for step in range(1, 9):
                    QTest.mouseMove(widget, start + (end - start) * (step / 8))
                    self.app.processEvents()
                QTest.mouseRelease(widget, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, end)
                self.app.processEvents()

                self.assertEqual(_table(win), [(VARS[0], '1.1', '', ''), (VARS[1], '2.1', '', ''),
                                               (VARS[2], '1.2', '', ''), (VARS[3], '2.2', '', '')])
                win.draw_clicked()
                self.assertEqual(_overlapping(win.canvas), [])

    def test_rows_not_drawn_yet_keep_their_place(self):
        win = self._window(['1', '2'])
        win.sigCfgWidget.model.append_dataframe(pd.DataFrame({'DS': ['csv'], 'Variable': [VARS[2]], 'Stack': ['3'],
                                                              'Plot type': ['PlotXY']}))

        self._arrange(win, layout.resized(win.canvas, _plot_with(win, VARS[1]), 2, 1, reserved=win.reserved_slots()),
                      'Resize plot')

        self.assertEqual([stack for _, stack, _, _ in _table(win)], ['1', '2', '4'])
        win.draw_clicked()
        self.assertEqual(_overlapping(win.canvas), [])

    def test_a_layout_gives_each_row_the_place_its_plot_takes_on_the_grid_picked(self):
        win = self._window(['1', '2', '3', '4'])

        win.canvasStack.currentWidget().lay_out(2, 2)
        self.app.processEvents()

        self.assertEqual([stack for _, stack, _, _ in _table(win)], ['1', '2', '1.2', '2.2'])

    def test_the_rows_of_the_plots_that_do_not_fit_take_stacks_of_the_last_cell_and_undo_takes_them_back(self):
        win = self._window(['1.1', '2.1', '2.1.2', '3.1'])
        before = _table(win)

        win.canvasStack.currentWidget().lay_out(1, 2)
        self.app.processEvents()

        self.assertEqual([stack for _, stack, _, _ in _table(win)], ['1.1', '1.2', '1.2.2', '1.2.3'])
        win.undo()
        self.app.processEvents()
        self.assertEqual(_table(win), before)
        win.redo()
        self.app.processEvents()
        win.draw_clicked()
        self.assertEqual(_overlapping(win.canvas), [])
        self.assertEqual(sorted(_plot_with(win, VARS[3]).signals), [1, 2, 3])
        self.assertIs(_plot_with(win, VARS[1]), _plot_with(win, VARS[3]))

    def test_rows_not_drawn_yet_keep_their_stack_when_their_plot_is_joined_and_after_undo(self):
        win = self._window(['1.1', '2.1', '3.1'])
        self._append(win, VARS[3], '2.1.2')
        before = _table(win)

        win.canvasStack.currentWidget().lay_out(1, 2)
        self.app.processEvents()

        self.assertEqual([stack for _, stack, _, _ in _table(win)], ['1.1', '1.2', '1.2.3', '1.2.2'])
        win.undo()
        self.app.processEvents()
        self.assertEqual(_table(win), before)

    def test_a_row_whose_data_cannot_be_read_draws_an_empty_stack_with_its_name_that_is_joined_as_the_others(self):
        win = self._window(['1.1', '2.1', '2.1.2', '3.1'], variables=[VARS[0], VARS[1], UNREAD, VARS[2]])

        win.canvasStack.currentWidget().lay_out(1, 2)
        self.app.processEvents()

        self.assertEqual([stack for _, stack, _, _ in _table(win)], ['1.1', '1.2', '1.2.2', '1.2.3'])
        self.assertEqual([[signal.name for signal in signals] for signals in win.canvas.plots[1][0].signals.values()],
                         [[VARS[1]], [UNREAD], [VARS[2]]])

    def test_a_row_whose_data_cannot_be_read_is_not_read_again_by_a_zoom_within_the_range_drawn(self):
        for impl in ('matplotlib', 'pyqt'):
            with self.subTest(impl):
                win = self._window(['1', '2'], impl=impl, variables=[VARS[0], UNREAD])
                win.canvas.shared_x_axis = True
                win.draw_clicked()
                parser = win.canvasStack.currentWidget()._parser
                impl_plot = parser._plot_impl_plot_lut[id(_plot_with(win, VARS[0]))][0]
                reads = []

                with patch.object(AccessHelper, '_request_data', side_effect=lambda **params: reads.append(params)):
                    for window in ((-2.0, 2.0), (-1.0, 1.5), (-3.0, 3.0)):
                        parser.set_oaw_axis_limits(impl_plot, 0, window)
                        self.app.processEvents()

                self.assertEqual(reads, [])

    def test_a_workspace_with_a_row_whose_data_cannot_be_read_opens_with_its_empty_plot(self):
        win = self._window(['1', '2'], variables=[VARS[0], UNREAD])
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = f'{folder.name}/workspace.json'

        win.export_json(path)
        win.import_json(path)

        self.assertEqual([[signal.name for signals in plot.signals.values() for signal in signals]
                          for plot, _ in layout.slots_of(win.canvas)], [[VARS[0]], [UNREAD]])

    def test_undo_and_redo_give_each_row_the_very_text_it_had(self):
        win = self._window(['1', '3', '3.1.2', '4'],
                           spans={'Row span': ['2', '', '', ''], 'Col span': ['1', '', '', '']})
        before = _table(win)

        win.canvasStack.currentWidget().lay_out(1, 2)
        self.app.processEvents()
        laid_out = _table(win)
        win.undo()
        self.app.processEvents()

        self.assertEqual(_table(win), before)
        self.assertEqual(laid_out, [(VARS[0], '1', '', '1'), (VARS[1], '1.2', '', ''), (VARS[2], '1.2.2', '', ''),
                                    (VARS[3], '1.2.3', '', '')])
        win.redo()
        self.app.processEvents()
        self.assertEqual(_table(win), laid_out)

    @unittest.skipUnless(hasattr(IplotQtCanvas, 'unstack'), "the installed iplotlib does not unstack plots")
    def test_the_rows_of_each_stack_unstacked_take_the_place_of_a_plot_and_undo_takes_them_back(self):
        win = self._window(['1', '2', '2.1.2', '2.1.3', '3'])
        before = _table(win)

        win.canvasStack.currentWidget().unstack(_plot_with(win, VARS[1]))
        self.app.processEvents()

        self.assertEqual([stack for _, stack, _, _ in _table(win)], ['1', '2', '3.1', '4.1', '5'])
        win.undo()
        self.app.processEvents()
        self.assertEqual(_table(win), before)
        win.redo()
        self.app.processEvents()
        win.draw_clicked()
        self.assertEqual(_overlapping(win.canvas), [])
        self.assertEqual([(plot.row, sorted(plot.signals)) for plot, _ in layout.slots_of(win.canvas)],
                         [(1, [1]), (2, [1]), (3, [1]), (4, [1]), (5, [1])])

    @unittest.skipUnless(hasattr(IplotQtCanvas, 'unstack'), "the installed iplotlib does not unstack plots")
    def test_a_row_of_a_stack_not_drawn_yet_stays_with_the_stack_drawn_before_it(self):
        win = self._window(['1', '1.1.3'])
        win.sigCfgWidget.append_dataframe(pd.DataFrame({'DS': ['csv'], 'Variable': [VARS[2]], 'Stack': ['1.1.2']}))

        win.canvasStack.currentWidget().unstack(_plot_with(win, VARS[0]))
        self.app.processEvents()

        self.assertEqual([stack for _, stack, _, _ in _table(win)], ['1', '2.1', '1.1.2'])

    @unittest.skipUnless(hasattr(IplotQtCanvas, 'unstack'), "the installed iplotlib does not unstack plots")
    def test_each_plot_of_a_wide_plot_unstacked_keeps_its_width_after_a_draw(self):
        win = self._window(['1', '1.1.2'], spans={'Row span': ['', ''], 'Col span': ['2', '']})

        win.canvasStack.currentWidget().unstack(_plot_with(win, VARS[0]))
        self.app.processEvents()
        win.draw_clicked()

        self.assertEqual([(plot.row, plot.col, plot.row_span, plot.col_span)
                          for plot, _ in layout.slots_of(win.canvas)],
                         [(1, 1, 1, 2), (2, 1, 1, 2)])

    @unittest.skipUnless(hasattr(IplotQtCanvas, 'unstack'), "the installed iplotlib does not unstack plots")
    def test_undo_and_redo_of_unstack_give_each_row_the_very_text_it_had(self):
        for spans in ({'Row span': ['2', ''], 'Col span': ['', '']}, {'Row span': ['', ''], 'Col span': ['', '2']}):
            with self.subTest(spans):
                win = self._window(['1', '1.1.2'], spans=spans)
                before = _table(win)
                win.canvasStack.currentWidget().unstack(_plot_with(win, VARS[0]))
                self.app.processEvents()
                unstacked = _table(win)

                win.undo()
                self.app.processEvents()
                self.assertEqual(_table(win), before)
                win.redo()
                self.app.processEvents()
                self.assertEqual(_table(win), unstacked)

    @unittest.skipUnless(hasattr(IplotQtCanvas, 'remove_plot'), "the installed iplotlib does not remove plots")
    def test_the_rows_of_a_plot_removed_lose_their_stack_and_undo_and_redo_take_it_back_and_forth(self):
        win = self._window(['1', '2', '2.1.2', '4'], spans={'Row span': ['', '2', '', ''], 'Col span': [''] * 4})
        # A row of the plot added since the Draw goes with it.
        self._append(win, VARS[4], '2.1.3')
        before = _table(win)

        win.canvasStack.currentWidget().remove_plot(_plot_with(win, VARS[1]))
        self.app.processEvents()

        removed = [(VARS[0], '1', '', ''), (VARS[1], '', '2', ''), (VARS[2], '', '', ''), (VARS[3], '4', '', ''),
                   (VARS[4], '', '', '')]
        self.assertEqual(_table(win), removed)
        self.assertEqual(win.canvasStack.currentWidget().get_next_undo_cmd_name(), 'Remove plot')
        win.undo()
        self.app.processEvents()
        self.assertEqual(_table(win), before)
        win.redo()
        self.app.processEvents()
        self.assertEqual(_table(win), removed)
        win.draw_clicked()
        self.assertEqual([(plot.row, [signal.name for signals in plot.signals.values() for signal in signals])
                          for plot, _ in layout.slots_of(win.canvas)], [(1, [VARS[0]]), (4, [VARS[3]])])

    @unittest.skipUnless(hasattr(IplotQtCanvas, 'remove_plot'), "the installed iplotlib does not remove plots")
    def test_plots_removed_one_after_the_other_from_the_same_place_take_back_their_own_rows(self):
        win = self._window(['1', '2', '3'])
        before = _table(win)
        qt_canvas = win.canvasStack.currentWidget()

        qt_canvas.remove_plot(_plot_with(win, VARS[1]))
        self._arrange(win, layout.moved(win.canvas, _plot_with(win, VARS[2]), 1, 0))
        self.assertEqual([stack for _, stack, _, _ in _table(win)], ['1', '', '2'])
        qt_canvas.remove_plot(_plot_with(win, VARS[2]))
        self.app.processEvents()
        self.assertEqual([stack for _, stack, _, _ in _table(win)], ['1', '', ''])

        for stacks in (['1', '', '2'], ['1', '', '3'], ['1', '2', '3']):
            win.undo()
            self.app.processEvents()
            self.assertEqual([stack for _, stack, _, _ in _table(win)], stacks)
        self.assertEqual(_table(win), before)

    @unittest.skipUnless(hasattr(IplotQtCanvas, 'remove_plot'), "the installed iplotlib does not remove plots")
    def test_remove_plot_in_the_menu_of_a_plot_removes_it_in_both_backends(self):
        for impl in ('matplotlib', 'pyqt'):
            with self.subTest(impl):
                win = self._window(['1.1', '2.1', '3.1'], impl=impl)
                win.resize(1200, 900)
                win.show()
                self.app.processEvents()
                qt_canvas = win.canvasStack.currentWidget()
                widget = qt_canvas._arranger._widget
                rows, cols = qt_canvas._grid_bounds()
                at = widget.mapFrom(qt_canvas, QPoint(round(cols[0] + (cols[1] - cols[0]) * 0.15),
                                                      round(rows[1] + (rows[2] - rows[1]) * 0.2)))
                QTest.mousePress(widget, Qt.MouseButton.RightButton, Qt.KeyboardModifier.NoModifier, at)
                QTest.mouseRelease(widget, Qt.MouseButton.RightButton, Qt.KeyboardModifier.NoModifier, at)
                self.app.processEvents()
                menu, = [widget for widget in QApplication.topLevelWidgets() if isinstance(widget, QMenu)
                         and widget.isVisible()]
                self.addCleanup(menu.close)

                next(action for action in menu.actions() if action.text() == 'Remove plot').trigger()
                self.app.processEvents()

                self.assertEqual([stack for _, stack, _, _ in _table(win)], ['1.1', '', '3.1'])
                self.assertEqual([plot is None for plot in win.canvas.plots[0]], [False, True, False])

    def test_a_draw_keeps_the_empty_cells_of_the_grid_picked_and_a_workspace_saves_them(self):
        win = self._window(['1', '2'])
        win.canvasStack.currentWidget().lay_out(2, 2)
        self.app.processEvents()

        win.draw_clicked()
        self.assertEqual((win.canvas.rows, win.canvas.cols), (2, 2))

        win.import_dict(json.loads(json.dumps(win.export_dict())))
        win.draw_clicked()
        self.assertEqual((win.canvas.rows, win.canvas.cols, win.canvas.layout_rows, win.canvas.layout_cols),
                         (2, 2, 2, 2))

    def test_the_canvas_takes_what_is_dragged_from_the_variable_search_or_the_table_only(self):
        win = self._window(['1'])
        browser = win.sigCfgWidget.selectVarDialog

        for source in [browser.tree, browser.tableView] + [widget.view() for widget in win.sigCfgWidget.item_widgets]:
            self.assertTrue(win.accepts_drop(source, None))
        self.assertFalse(win.accepts_drop(None, None))
        self.assertFalse(win.accepts_drop(win.sigCfgWidget, None))

    def test_the_rows_selected_in_the_table_are_dragged_as_their_variables_and_never_moved_out_of_it(self):
        win = self._window(['1', '2'])
        model = win.sigCfgWidget.model
        variable = model.get_dataframe().columns.get_loc('Variable')

        for widget in win.sigCfgWidget.item_widgets:
            self.assertTrue(widget.view().dragEnabled())
            self.assertEqual(widget.view().dragDropMode(), QAbstractItemView.DragDropMode.DragOnly)
        self.assertTrue(model.flags(model.createIndex(1, variable)) & Qt.ItemFlag.ItemIsDragEnabled)
        self.assertEqual(model.mimeData([model.createIndex(1, variable), model.createIndex(1, 0),
                                         model.createIndex(0, 0)]).text(), f'{VARS[0]}\n{VARS[1]}')
        # A move would have the view take the rows dropped out of the table.
        self.assertEqual(model.supportedDragActions(), Qt.DropAction.CopyAction)

    def test_a_press_on_a_row_not_selected_selects_by_dragging_and_one_on_a_selected_row_drags_the_rows(self):
        win = self._window(['1', '2', '3', '4'])
        win.resize(1400, 900)
        win.show()
        self.app.processEvents()
        view = win.sigCfgWidget.item_widgets[0].view()
        drags = []
        view.startDrag = drags.append
        column = win.sigCfgWidget.model.get_dataframe().columns.get_loc('Variable')

        def press_and_move(first_row, last_row) -> list:
            first = view.visualRect(view.model().index(first_row, column)).center()
            last = view.visualRect(view.model().index(last_row, column)).center()
            QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, first)
            for step in range(1, 11):
                point = QPointF(first.x(), first.y() + (last.y() - first.y()) * step / 10)
                QApplication.sendEvent(view.viewport(), QMouseEvent(
                    QEvent.Type.MouseMove, point, view.viewport().mapToGlobal(point), Qt.MouseButton.NoButton,
                    Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
            QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, last)
            return sorted({index.row() for index in view.selectionModel().selectedIndexes()})

        view.clearSelection()
        self.assertEqual(press_and_move(0, 2), [0, 1, 2])
        self.assertEqual(drags, [])
        press_and_move(1, 3)
        self.assertEqual(len(drags), 1)

    def test_rows_dragged_from_the_table_onto_a_plot_go_to_the_stack_dropped_on_with_the_spans_of_the_plot(self):
        win = self._window(['1', '1.1.2', '3', '4'], spans={'Row span': ['2', '', '', ''], 'Col span': [''] * 4})
        view = win.sigCfgWidget.item_widgets[0].view()
        view.selectRow(2)
        flags = view.selectionModel().SelectionFlag
        view.selectionModel().select(view.model().index(3, 1), flags.Select | flags.Rows)

        win.on_drop_plot(DropInfo(1, 1, 2, view))

        self.assertEqual(_table(win), [(VARS[0], '1', '2', ''), (VARS[1], '1.1.2', '', ''),
                                       (VARS[2], '1.1.2', '2', ''), (VARS[3], '1.1.2', '2', '')])
        self.assertEqual([len(signals) for signals in _plot_with(win, VARS[0]).signals.values()], [1, 3])
        self.assertEqual(_overlapping(win.canvas), [])

    def test_rows_dragged_from_the_table_onto_an_empty_cell_make_a_plot_there(self):
        win = self._window(['1', '2'], spans={'Row span': ['', '2'], 'Col span': ['', '']})
        win.canvasStack.currentWidget().lay_out(3, 2)
        self.app.processEvents()
        view = win.sigCfgWidget.item_widgets[0].view()
        view.selectRow(1)

        win.on_drop_plot(DropInfo(3, 2, None, view))

        self.assertEqual(_table(win), [(VARS[0], '1', '', ''), (VARS[1], '3.2', '', '')])
        self.assertEqual((_plot_with(win, VARS[1]).row, _plot_with(win, VARS[1]).col), (3, 2))

    def test_rows_dragged_onto_a_plot_keep_its_size_and_the_plot_they_leave_keeps_its_own(self):
        win = self._window(['1', '1.1.3', '3', '3.1.2'], spans={'Row span': ['2', '', '2', ''], 'Col span': [''] * 4})
        view = win.sigCfgWidget.item_widgets[0].view()

        view.selectRow(0)
        win.on_drop_plot(DropInfo(1, 1, 2, view))
        view.selectRow(2)
        win.on_drop_plot(DropInfo(1, 1, 4, view))

        self.assertEqual(_table(win), [(VARS[0], '1.1.2', '2', ''), (VARS[1], '1.1.3', '', ''),
                                       (VARS[2], '1.1.4', '2', ''), (VARS[3], '3.1.2', '2', '')])
        self.assertEqual([(plot.row, plot.col, plot.row_span, plot.col_span)
                          for plot, _ in layout.slots_of(win.canvas)],
                         [(1, 1, 2, 1), (3, 1, 2, 1)])

    def test_rows_dragged_from_the_table_onto_their_own_stack_change_nothing(self):
        win = self._window(['1', '3'], spans={'Row span': ['2', ''], 'Col span': ['', '']})
        before = _table(win)
        view = win.sigCfgWidget.item_widgets[1].view()
        view.selectRow(0)

        with patch.object(win, 'draw_clicked') as draw:
            win.on_drop_plot(DropInfo(1, 1, 1, view))

        draw.assert_not_called()
        self.assertEqual(_table(win), before)

    def test_variables_dragged_from_the_list_of_the_variable_search_go_to_the_table_where_they_were_dropped(self):
        win = self._window(['1'])
        listed = win.sigCfgWidget.selectVarDialog.tableView
        listed.model.add_row(['csv', VARS[3]])
        listed.model.add_row(['csv', VARS[4]])
        listed.selectRow(1)

        win.on_drop_plot(DropInfo(1, 2, None, listed))

        self.assertEqual(_table(win), [(VARS[0], '1', '', ''), (VARS[4], '1.2', '', '')])
        self.assertEqual((_plot_with(win, VARS[4]).row, _plot_with(win, VARS[4]).col), (1, 2))

    def test_variables_dropped_from_the_variable_search_are_drawn_where_they_were_dropped(self):
        for impl in ('matplotlib', 'pyqt'):
            with self.subTest(impl):
                win = self._window(['1'], impl=impl)
                win.resize(1200, 900)
                win.show()
                self.app.processEvents()
                qt_canvas = win.canvasStack.currentWidget()
                qt_canvas.lay_out(2, 2)
                self.app.processEvents()
                widget = qt_canvas._arranger._widget
                rows, cols = qt_canvas._grid_bounds()
                # What a drag from the variable search takes: its source cannot be given to a drag made up here.
                qt_canvas.accepts_drop = lambda source, mime: True

                with _dragging(win, [VARS[1], VARS[2]]):
                    _drop(widget, widget.mapFrom(qt_canvas, QPoint(round((cols[1] + cols[2]) / 2),
                                                                   round((rows[1] + rows[2]) / 2))))
                    self.app.processEvents()

                self.assertEqual(_table(win), [(VARS[0], '1', '', ''), (VARS[1], '2.2', '', ''),
                                               (VARS[2], '2.2', '', '')])
                self.assertEqual((_plot_with(win, VARS[1]).row, _plot_with(win, VARS[1]).col), (2, 2))
                self.assertIs(_plot_with(win, VARS[1]), _plot_with(win, VARS[2]))
                self.assertEqual((win.canvas.rows, win.canvas.cols), (2, 2))

    def test_a_variable_dropped_on_a_plot_goes_to_the_stack_dropped_on(self):
        win = self._window(['1', '1.1.2'])

        with _dragging(win, [VARS[2]]):
            win.on_drop_plot(DropInfo(1, 1, 2, win.sigCfgWidget.selectVarDialog.tree))

        self.assertEqual(_table(win)[-1], (VARS[2], '1.1.2', '', ''))
        self.assertIs(_plot_with(win, VARS[2]), _plot_with(win, VARS[0]))

    def test_a_drop_from_an_iplotlib_that_does_not_tell_the_stack_goes_to_the_first_one(self):
        win = self._window(['1'])

        with _dragging(win, [VARS[2]]):
            win.on_drop_plot(SimpleNamespace(row=1, col=2, dragged_item=None))

        self.assertEqual(_table(win)[-1], (VARS[2], '1.2', '', ''))

    def test_moving_a_plot_reads_no_data(self):
        win = self._window(['1', '2', '3'])
        drawn = {name: np.asarray(signal.y_data).copy()
                 for name, signal in ((s.name, s) for s in win.canvasStack.currentWidget().get_signals(win.canvas))}

        with patch.object(AccessHelper, '_request_data', side_effect=AssertionError("read again")):
            self._arrange(win, layout.moved(win.canvas, _plot_with(win, VARS[2]), 0, 0))

        for signal in win.canvasStack.currentWidget().get_signals(win.canvas):
            np.testing.assert_array_equal(np.asarray(signal.y_data), drawn[signal.name])


class WaveformFromTheVariableSearchTest(unittest.TestCase):
    """The variable search tells the data type of the variables it adds: a waveform, whose samples are arrays, gets
    the row that plots it with a slider, through the list, the tree and their buttons."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.app = ensure_qapp()
        write_csv_datasource_config()
        AppDataAccess.initialize()
        AccessHelper.da = AppDataAccess.get_data_access()

    def _added(self, how: str) -> list:
        """Plot type, x, y and z of the rows of a waveform and of a value added from the variable search."""
        win = _drawn_window(self, ['1'])
        browser = win.sigCfgWidget.selectVarDialog
        types = {VARS[3]: 'WAVEFORM', VARS[4]: 'DOUBLE'}
        with patch.object(win, 'draw_clicked'):
            if how == 'button':
                browser.cmd_finish.emit(pd.DataFrame({'DS': ['csv', 'csv'], 'Variable': list(types),
                                                      'Type': list(types.values())}))
            elif how == 'list':
                if 'Type' not in browser.tableView.model.dataframe.columns:
                    self.skipTest("the installed iplotWidgets does not list the data type of the variables")
                for name, data_type in types.items():
                    browser.tableView.model.add_row(['csv', name, data_type])
                # Each on an empty cell of its own: they can't share a plot.
                for listed, cell in enumerate(((1, 2), (2, 1))):
                    browser.tableView.selectRow(listed)
                    win.on_drop_plot(DropInfo(*cell, None, browser.tableView))
            else:
                for name, cell in zip(types, ((1, 2), (2, 1))):
                    with _dragging(win, [name], types):
                        win.on_drop_plot(DropInfo(*cell, None, browser.tree))
        df = win.sigCfgWidget.model.get_dataframe()
        self.assertNotIn('Type', df.columns)
        return [tuple(df[column].iloc[i] for column in ('Variable', 'Plot type', 'x', 'y', 'z'))
                for i in range(len(df)) if df['Variable'].iloc[i] in types]

    def test_a_waveform_added_from_the_variable_search_is_plotted_with_a_slider(self):
        for how in ('button', 'list', 'tree'):
            with self.subTest(how):
                self.assertEqual(self._added(how), [
                    (VARS[3], 'PlotXYWithSlider', 'np.arange(np.shape(${self}.data)[-1])', '${self}.data',
                     '${self}.time'),
                    (VARS[4], '', '', '', '')])

    def test_a_waveform_dropped_where_it_would_share_a_plot_of_another_type_is_not_added(self):
        # That plot would not be drawn, with the rows it had.
        win = _drawn_window(self, ['1'])
        tree = win.sigCfgWidget.selectVarDialog.tree
        # The message says what to do: on another plot or cell alone, or apart from the variables of other plots.
        for where, variables, advice in (
                ((1, 1), [VARS[3]], "drop it on an empty cell or on a plot of the same type."),
                ((1, 1), [VARS[2], VARS[3]], "drop them on an empty cell or on a plot of the same type."),
                ((1, 2), [VARS[3], VARS[4]], "drag the waveforms and the other variables separately.")):
            with self.subTest(where=where, variables=variables):
                before = _table(win)
                waveforms = {VARS[2]: 'WAVEFORM', VARS[3]: 'WAVEFORM'}
                with _dragging(win, variables, waveforms), patch.object(win, 'draw_clicked') as draw:
                    win.on_drop_plot(DropInfo(*where, None, tree))

                self.assertEqual(_table(win), before)
                draw.assert_not_called()
                self.assertEqual(win.statusBar().currentMessage(),
                                 f"A plot can't mix PlotXY and PlotXYWithSlider: {advice}")
                self.assertIsNotNone(_plot_with(win, VARS[0]))


@unittest.skipUnless(layout is not None and hasattr(IplotQtCanvas, 'plotsArranged'),
                     "the installed iplotlib does not lay plots out")
class RememberedLayoutTest(SettingsInTempDir, unittest.TestCase):
    """The grid picked with the Layout tool is the one a new session starts with."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        write_csv_datasource_config()
        AppDataAccess.initialize()
        AccessHelper.da = AppDataAccess.get_data_access()

    def setUp(self):
        super().setUp()
        self.addCleanup(setattr, AccessHelper, 'pool', AccessHelper.pool)
        AccessHelper.pool = None

    def test_a_new_session_starts_with_the_grid_last_picked_with_the_layout_tool(self):
        win = _drawn_window(self, ['1', '2'])
        win.lay_out(2, 3)
        self.app.processEvents()

        canvas = Canvas()
        apply_remembered_layout(canvas)

        self.assertEqual((canvas.rows, canvas.cols, canvas.layout_rows, canvas.layout_cols, canvas.plots),
                         (2, 3, 2, 3, [[], [], []]))
        session = MTMainWindow(canvas, AccessHelper.da, {"range": {}}, app_version='test',
                               data_sources=AccessHelper.da.get_connected_data_source_names(),
                               blueprint=mtBlueprintParser.DEFAULT_BLUEPRINT)
        self.addCleanup(session.close)
        self.assertEqual(session.canvasStack.currentWidget().current_layout(), (2, 3))

    def test_a_session_starts_with_no_grid_until_one_is_picked(self):
        canvas = Canvas()

        apply_remembered_layout(canvas)

        self.assertEqual((canvas.layout_rows, canvas.layout_cols), (None, None))

    def test_a_grid_the_plots_could_not_be_laid_out_on_is_not_remembered(self):
        win = _drawn_window(self, ['1', '2'])
        win.canvas.streaming = True

        win.lay_out(2, 3)

        self.assertIsNone(QSettings().value('layout/rows'))


class StackPlaceTest(unittest.TestCase):

    def test_the_place_of_a_stack_is_that_of_the_plot_a_draw_puts_it_in(self):
        self.assertEqual([_stack_place(stack) for stack in ('2', '2.3', ' 2.3.4 ', 2)], [(2, 1), (2, 3), (2, 3), (2, 1)])

    def test_a_stack_a_draw_leaves_out_has_no_place(self):
        self.assertEqual([_stack_place(stack) for stack in ('', 'x', '0', '1.0', '1.1.0', '1.2.3.4')], [None] * 6)


if __name__ == '__main__':
    unittest.main()
