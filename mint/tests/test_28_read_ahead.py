"""Draw reads the data of each plot in the background, through AccessHelper.pool (worker
threads), and draws each plot once they arrive; the relative-time refresh and the workspace
import read the data of all their rows at once. Either way, the canvas is built from those
results exactly as from reads made in the GUI thread."""

import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack
from unittest.mock import patch

import numpy as np
import pandas as pd
from PySide6.QtCore import QCoreApplication, QTimer, Qt
from PySide6.QtGui import QAction
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMessageBox
from iplotDataAccess.appDataAccess import AppDataAccess
from iplotlib.core.canvas import Canvas
from iplotlib.qt.gui.iplotQtCanvas import IplotQtCanvas
from iplotlib.interface.iplotSignalAdapter import AccessHelper, ParserHelper
from mint.app.createApp import data_access_workers
from mint.gui.mtMainWindow import MTMainWindow
from mint.models.accessModes.mtGeneric import MTGenericAccessMode
from mint.models.utils import mtBlueprintParser
from mint.tests.fixtures import CSV_DIR, write_csv_datasource_config
from mint.tests.qAppSingleton import ensure_qapp

PULSE_ID = 'ITER:MCTB-TEST/111'
OTHER_PULSE_ID = 'ITER:MCTB-TEST/222'
VAR1, VAR2 = 'MAG-MCTB-F1:VAR1', 'MAG-MCTB-F1:VAR2'
_read_in_this_thread = AccessHelper._request_data


def _read_as_workers(requests) -> dict:
    results = {}
    for params in requests:
        try:
            results[AccessHelper.request_key(params)] = _read_in_this_thread(**dict(params))
        except Exception as e:
            results[AccessHelper.request_key(params)] = e
    return results


class _PendingStub:
    def __init__(self, pool, requests, on_done, on_stopped=None, progress=None):
        self.pool = pool
        self.requests = requests
        self.on_done = on_done
        self.on_stopped = on_stopped
        self.progress = progress
        self.cancelled = False
        # As AccessPool: how many of the requests are read, at once.
        self.tell(0)

    def tell(self, done):
        total = len({AccessHelper.request_key(params) for params in self.requests})
        if self.progress is not None and total and not self.cancelled:
            self.progress(done, total)

    def cancel(self):
        self.cancelled = True

    def arrive(self):
        if not self.cancelled and not self.pool.shut_down:
            self.on_done(_read_as_workers(self.requests))

    def stop(self):
        if not self.cancelled and self.on_stopped is not None:
            self.on_stopped()


class _PoolStub:
    """Reads in this thread, like the workers would, and records what it is asked: what fetch() asks for at once,
    and what fetch_later() asks for once the event loop runs, as the workers deliver it."""

    def __init__(self, interrupted=False, held=False):
        self.requests = []
        self.cache_clears = 0
        self.interrupted = interrupted
        # Whether fetch_later() keeps the requests until arrive() delivers them.
        self.held = held
        self.pending = []
        self.shut_down = False

    def prepare(self, data_source_names):
        pass

    def fetch(self, requests, progress=None):
        requests = list(requests)
        self.requests.append(requests)
        if self.interrupted:
            return None
        results = _read_as_workers(requests)
        if progress is not None:
            progress(len(results), len(results))
        return results

    def fetch_later(self, requests, on_done, on_stopped=None, progress=None):
        requests = list(requests)
        self.requests.append(requests)
        pending = _PendingStub(self, requests, on_done, on_stopped, progress)
        if self.held:
            self.pending.append(pending)
        else:
            QTimer.singleShot(0, pending.arrive)
        return pending

    def arrive(self, count=1):
        """Deliver the first `count` requests that fetch_later() kept."""
        for pending in self.pending[:count]:
            pending.arrive()
        del self.pending[:count]

    def clear_cache(self):
        self.cache_clears += 1

    def shutdown(self):
        # As AccessPool: the reads still kept say that they stopped, from the event loop.
        self.shut_down = True
        for pending in self.pending:
            QTimer.singleShot(0, pending.stop)
        self.pending = []


def _drawn_data(win):
    return {signal.name: np.asarray(signal.y_data).copy()
            for signal in win.canvasStack.currentWidget().get_signals(win.canvas)}


def _drawn(win):
    """Label and values of every signal drawn, in drawing order."""
    return [(signal.label, np.asarray(signal.y_data).tolist())
            for signal in win.canvasStack.currentWidget().get_signals(win.canvas)]


def _status(win):
    return win.sigCfgWidget.model.get_dataframe()['Status'].tolist()


def _preferences(win) -> list:
    """The plots that the tree of the Preferences window lists, by column, as their places in the canvas."""
    canvas_item = win.canvasStack.model().item(0, 0)
    places = {id(plot): (i, j) for i, column in enumerate(win.canvas.plots) for j, plot in enumerate(column)
              if plot is not None}
    return [[places.get(id(canvas_item.child(c).child(p).data(Qt.ItemDataRole.UserRole)))
             for p in range(canvas_item.child(c).rowCount())] for c in range(canvas_item.rowCount())]


def _places_say(win) -> dict:
    """What the places of the plots that wait for their data say, by place."""
    parser = win.canvasStack.currentWidget()._parser
    return {place: text.get_text() for place, text in parser._pending_texts.items()}


def _drawn_when_done(win, seconds: float = 30):
    """The window, once its Draw has drawn every plot (see MTMainWindow._draw_in_background)."""
    deadline = time.monotonic() + seconds
    while win._drawing is not None and time.monotonic() < deadline:
        QTest.qWait(5)
    return win


class _MainWindowTestCase(unittest.TestCase):
    def setUp(self):
        self._pool = AccessHelper.pool
        self.addCleanup(setattr, AccessHelper, 'pool', self._pool)

    def _main_window(self, rows) -> MTMainWindow:
        win = MTMainWindow(Canvas(), AccessHelper.da, {"range": {}}, app_version='test',
                           data_sources=AccessHelper.da.get_connected_data_source_names(),
                           blueprint=mtBlueprintParser.DEFAULT_BLUEPRINT, impl='matplotlib')
        self.addCleanup(win.close)
        win.dataRangeSelector.import_dict({'mode': MTGenericAccessMode.PULSE_NUMBER, 'pulse_nb': [PULSE_ID],
                                           'base': 'Second(s)', 't_start': '-5', 't_end': '4'})
        win.sigCfgWidget.model.set_dataframe(pd.DataFrame(rows))
        return win

    def _workspace_file(self, workspace: dict) -> str:
        path = os.path.join(tempfile.mkdtemp(), 'workspace.json')
        self.addCleanup(shutil.rmtree, os.path.dirname(path))
        with open(path, 'w') as f:
            json.dump(workspace, f)
        return path


@unittest.skipUnless(hasattr(AccessHelper, 'prefetched'), "the installed iplotlib does not read ahead")
class ReadAheadTest(_MainWindowTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = ensure_qapp()
        write_csv_datasource_config()
        AppDataAccess.initialize()
        AccessHelper.da = AppDataAccess.get_data_access()

    def _two_plots(self):
        return self._main_window({'DS': ['csv', 'csv'], 'Variable': [VAR1, VAR2],
                                  'Stack': ['1.1', '1.2'], 'Plot type': ['PlotXY', 'PlotXY']})

    def test_draw_reads_each_plot_in_the_background_and_draws_the_same_data(self):
        AccessHelper.pool = None
        expected = self._two_plots()
        expected.draw_clicked()

        AccessHelper.pool = pool = _PoolStub()
        win = self._two_plots()
        with patch.object(AccessHelper, '_request_data', side_effect=AssertionError("read in the GUI thread")):
            win.draw_clicked()
            drawn_at_once = list(pool.requests)
            _drawn_when_done(win)

        self.assertEqual([[params['varname'] for params in requests] for requests in pool.requests], [[VAR1], [VAR2]])
        self.assertEqual(len(drawn_at_once), 2)
        drawn, reference = _drawn_data(win), _drawn_data(expected)
        self.assertEqual(set(drawn), set(reference))
        for name in reference:
            self.assertGreater(len(reference[name]), 0)
            np.testing.assert_array_equal(drawn[name], reference[name])

    def test_a_waveform_with_no_data_in_the_range_leaves_its_place_and_the_other_plots_are_drawn(self):
        # A plot with a slider and nothing to go through cannot be drawn: it stopped the Draw.
        rows = {'DS': ['csv'] * 3, 'Variable': [VAR1, 'NO-SUCH-VAR', VAR2], 'Stack': ['1', '2', '3'],
                'x': ['', 'np.arange(np.shape(${self}.data)[-1])', ''], 'z': ['', '${self}.time', ''],
                'Plot type': ['PlotXY', 'PlotXYWithSlider', 'PlotXY']}
        for pool in (None, _PoolStub()):
            with self.subTest(in_the_background=pool is not None):
                AccessHelper.pool = pool
                win = self._main_window(rows)
                with patch.object(QMessageBox, 'exec', side_effect=AssertionError("told an error")):
                    win.draw_clicked()
                    _drawn_when_done(win)

                self.assertIsNone(win._drawing)
                self.assertEqual([[type(plot).__name__ if plot else None for plot in column]
                                  for column in win.canvas.plots], [['PlotXY', None, 'PlotXY']])

    def test_rows_that_are_not_read_are_not_read_in_the_background(self):
        AccessHelper.pool = pool = _PoolStub()
        win = self._main_window({'DS': ['csv', 'csv'], 'Variable': [VAR1, VAR2],
                                 'Stack': ['1.1', ''], 'Plot type': ['PlotXY', 'PlotXY']})

        _drawn_when_done(win).draw_clicked()
        _drawn_when_done(win)

        self.assertEqual([params['varname'] for requests in pool.requests for params in requests], [VAR1])

    def test_a_row_that_uses_an_alias_that_failed_is_not_drawn(self):
        rows = {'DS': ['csv', 'csv'], 'Variable': ['NO-SUCH-VAR', ''], 'Alias': ['B', 'C'],
                'y': ['', '${B}.data*2'], 'Stack': ['', '1.1'], 'Plot type': ['PlotXY', 'PlotXY']}
        for pool in (None, _PoolStub()):
            with self.subTest(pool=pool):
                AccessHelper.pool = pool
                win = self._main_window(rows)

                win.draw_clicked()
                _drawn_when_done(win)

                self.assertEqual(_status(win)[1], 'Invalid|The y expression uses B, whose row has an error')
                self.assertEqual(win.sigCfgWidget.model._table_fails.at[1, 'y'], 2)
                self.assertEqual(_drawn(win), [])

    def test_an_interrupted_read_leaves_the_canvas_alone(self):
        # The rows read before the others, whose alias another row uses in y.
        win = self._main_window({'DS': ['csv', 'csv'], 'Variable': [VAR1, ''], 'Alias': ['a', 'b'],
                                 'y': ['', '${a}.data*2'], 'Stack': ['1.1', '1.2'], 'Plot type': ['PlotXY', 'PlotXY']})
        AccessHelper.pool = _PoolStub(interrupted=True)

        with patch.object(win.qtcanvas, 'set_canvas') as set_canvas:
            win.draw_clicked()

        set_canvas.assert_not_called()

    def test_a_refresh_tick_that_comes_while_reading_is_skipped(self):
        # The rows read before the others, whose alias another row uses in y.
        win = self._main_window({'DS': ['csv', 'csv'], 'Variable': [VAR1, ''], 'Alias': ['a', 'b'],
                                 'y': ['', '${a}.data*2'], 'Stack': ['1.1', '1.2'], 'Plot type': ['PlotXY', 'PlotXY']})
        AccessHelper.pool = pool = _PoolStub()

        def fetch_during_a_tick(requests, progress=None):
            win.on_timeout()
            return _PoolStub.fetch(pool, requests, progress)

        pool.fetch = fetch_during_a_tick
        with patch.object(win, 'build', wraps=win.build) as build:
            win.draw_clicked()
            win.on_timeout()
            _drawn_when_done(win)

        self.assertEqual(build.call_count, 0)
        self.assertFalse(win._reading_ahead)

    def test_a_refresh_tick_reads_ahead(self):
        AccessHelper.pool = pool = _PoolStub()
        win = self._two_plots()
        win.draw_clicked()
        _drawn_when_done(win)
        drawn = len(pool.requests)

        with patch.object(AccessHelper, '_request_data', side_effect=AssertionError("read in the GUI thread")):
            win.on_timeout()

        self.assertEqual(len(pool.requests), drawn + 1)
        self.assertEqual(len(_drawn(win)), 2)

    def test_progress_is_shown_while_reading(self):
        AccessHelper.pool = _PoolStub()
        win = self._two_plots()
        said = []
        win.statusBar().messageChanged.connect(said.append)

        win.draw_clicked()
        shown = not win._progressBar.isHidden()
        _drawn_when_done(win)

        self.assertTrue(shown)
        progress = [message for message in said if message.startswith('Retrieving data (')]
        self.assertEqual(progress, ['Retrieving data (0/2) ..', 'Retrieving data (1/2) ..'])
        self.assertTrue(win._progressBar.isHidden())

    @unittest.skipUnless(hasattr(IplotQtCanvas, 'show_pending_progress'), "the installed iplotlib tells no progress")
    def test_the_place_of_each_plot_says_how_many_of_its_data_are_read(self):
        AccessHelper.pool = pool = _PoolStub(held=True)
        win = self._main_window({'DS': ['csv'] * 3, 'Variable': [VAR1, VAR2, VAR1], 'Stack': ['1.1', '1.1', '1.2'],
                                 'Plot type': ['PlotXY'] * 3})

        win.draw_clicked()
        at_once = _places_say(win)
        # The first read is that of the first plot, of two signals.
        pool.pending[0].tell(1)
        meanwhile = _places_say(win)
        pool.arrive(len(pool.pending))
        _drawn_when_done(win)

        # By place of the canvas, column and row from 0: the plot of two signals beside the one of one.
        self.assertEqual(at_once, {(0, 0): 'Retrieving data (0/2) ..', (1, 0): 'Retrieving data (0/1) ..'})
        self.assertEqual(meanwhile, {(0, 0): 'Retrieving data (1/2) ..', (1, 0): 'Retrieving data (0/1) ..'})
        self.assertEqual(_places_say(win), {})

    def test_the_status_bar_says_ready_once_the_draw_is_done(self):
        AccessHelper.pool = _PoolStub()
        win = self._two_plots()
        said = []
        win.statusBar().messageChanged.connect(said.append)

        win.draw_clicked()
        _drawn_when_done(win)

        self.assertEqual([message for message in said if message == 'Ready.'], ['Ready.'])
        self.assertEqual(said[-1], 'Ready.')

    @unittest.skipUnless(hasattr(IplotQtCanvas, 'viewReadsChanged'), "the installed iplotlib reads no view ahead")
    def test_the_status_bar_says_that_data_are_read_until_the_views_have_them(self):
        AccessHelper.pool = _PoolStub()
        win = self._two_plots()
        win.draw_clicked()
        _drawn_when_done(win)

        win.qtcanvas.viewReadsChanged.emit(2)
        QTest.qWait(10)
        reading = win.statusBar().currentMessage()
        # What MINT does meanwhile ends while the views still wait.
        win.indicate_ready()
        still_reading = win.statusBar().currentMessage()
        win.qtcanvas.viewReadsChanged.emit(0)
        QTest.qWait(10)

        self.assertEqual((reading, still_reading), ('Retrieving data...', 'Retrieving data...'))
        self.assertEqual(win.statusBar().currentMessage(), 'Ready.')

    @unittest.skipUnless(hasattr(IplotQtCanvas, 'viewReadsChanged'), "the installed iplotlib reads no view ahead")
    def test_the_status_bar_says_ready_when_the_views_get_their_data_as_it_says_they_wait(self):
        AccessHelper.pool = _PoolStub()
        win = self._two_plots()
        win.draw_clicked()
        _drawn_when_done(win)
        process_events = QCoreApplication.processEvents
        arrived = []

        def arriving(*args):
            # The data are read in less time than the status bar takes to say that they are read.
            if not arrived:
                arrived.append(True)
                win.qtcanvas.viewReadsChanged.emit(0)
            process_events(*args)
            process_events(*args)

        with patch('mint.gui.mtMainWindow.QCoreApplication') as application:
            application.processEvents.side_effect = arriving
            win.qtcanvas.viewReadsChanged.emit(1)
            QTest.qWait(10)
        QTest.qWait(10)

        self.assertTrue(arrived)
        self.assertEqual(win.statusBar().currentMessage(), 'Ready.')
        self.assertTrue(win._progressBar.isHidden())

    @unittest.skipUnless(hasattr(IplotQtCanvas, 'viewReadsChanged'), "the installed iplotlib reads no view ahead")
    def test_the_status_bar_says_that_data_are_read_after_each_change_of_the_views(self):
        AccessHelper.pool = _PoolStub()
        win = self._two_plots()
        win.draw_clicked()
        _drawn_when_done(win)
        said = []

        for _ in range(2):
            for count in (2, 0):
                win.qtcanvas.viewReadsChanged.emit(count)
                QTest.qWait(10)
                said.append(win.statusBar().currentMessage())

        self.assertEqual(said, ['Retrieving data...', 'Ready.'] * 2)

    @unittest.skipUnless(hasattr(IplotQtCanvas, 'viewReadsChanged'), "the installed iplotlib reads no view ahead")
    def test_the_data_read_for_the_views_leave_alone_what_else_the_status_bar_says(self):
        AccessHelper.pool = _PoolStub()
        win = self._two_plots()
        win.draw_clicked()
        _drawn_when_done(win)
        # A read of MINT in progress, which shows its own progress.
        win._report_read_progress(1, 2)
        win._progressBar.show()

        for count in (2, 1, 0):
            win.qtcanvas.viewReadsChanged.emit(count)
            QTest.qWait(10)

        self.assertEqual(win.statusBar().currentMessage(), 'Retrieving data (1/2) ..')
        self.assertFalse(win._progressBar.isHidden())
        self.assertEqual((win._progressBar.maximum(), win._progressBar.value()), (2, 1))

    def test_a_pool_that_fails_leaves_the_reads_to_the_gui_thread(self):
        AccessHelper.pool = None
        expected = self._two_plots()
        expected.draw_clicked()

        class _FailingPool(_PoolStub):
            def fetch(self, requests, progress=None):
                raise RuntimeError("the workers cannot start")

            def fetch_later(self, requests, on_done, on_stopped=None, progress=None):
                raise RuntimeError("the workers cannot start")

        AccessHelper.pool = pool = _FailingPool()
        win = self._two_plots()
        win.draw_clicked()

        self.assertIsNone(AccessHelper.pool)
        self.assertTrue(pool.shut_down)
        self.assertEqual(_drawn(win), _drawn(expected))
        self.assertTrue(win._progressBar.isHidden())
        self.assertFalse(win._reading_ahead)

    def test_the_preferences_list_the_plots_of_a_draw_read_in_the_background(self):
        AccessHelper.pool = None
        expected = self._two_plots()
        expected.draw_clicked()

        AccessHelper.pool = _PoolStub()
        win = self._two_plots()
        win.draw_clicked()
        _drawn_when_done(win)

        self.assertEqual(_preferences(win), _preferences(expected))
        self.assertEqual(sum(len(column) for column in _preferences(win)), 2)

    def test_a_draw_whose_worker_threads_stop_while_it_reads_the_rows_used_in_xyz_ends(self):
        AccessHelper.pool = None
        rows = {'DS': ['csv', 'csv'], 'Variable': [VAR1, VAR2], 'Alias': ['A', ''], 'y': ['', '${A}.data*2'],
                'Stack': ['1.1', '1.2'], 'Plot type': ['PlotXY', 'PlotXY']}
        expected = self._main_window(rows)
        expected.draw_clicked()

        class _FailingPool(_PoolStub):
            def fetch(self, requests, progress=None):
                raise RuntimeError("the workers cannot read")

        AccessHelper.pool = _FailingPool()
        win = self._main_window(rows)
        win.draw_clicked()
        _drawn_when_done(win)

        self.assertIsNone(win._drawing)
        self.assertEqual(win.statusBar().currentMessage(), 'Ready.')
        self.assertEqual(_drawn(win), _drawn(expected))

    def test_a_draw_ends_when_the_worker_threads_stop_while_it_reads(self):
        AccessHelper.pool = None
        expected = self._two_plots()
        expected.draw_clicked()

        AccessHelper.pool = pool = _PoolStub(held=True)
        win = self._two_plots()
        win.draw_clicked()
        pool.arrive()
        # As iplotlib does when a read for a view finds that the worker threads cannot read.
        AccessHelper.pool = None
        pool.shutdown()
        _drawn_when_done(win)

        self.assertIsNone(win._drawing)
        self.assertEqual(win.canvasStack.currentWidget()._parser.pending_places, {})
        self.assertEqual(_drawn(win), _drawn(expected))

    def test_a_draw_that_replaces_one_still_reading_keeps_the_properties_of_its_plots(self):
        AccessHelper.pool = None
        win = self._two_plots()
        win.draw_clicked()
        plot = win.canvas.plots[1][0]
        plot.plot_title = 'Title of 1.2'
        # A colour the user chose.
        plot.signals[1][0].color, plot.signals[1][0].new_color = '#123456', True

        AccessHelper.pool = pool = _PoolStub(held=True)
        win.draw_clicked()
        pool.arrive()
        # The user draws again while the second plot still waits for its data.
        win.draw_clicked()
        pool.arrive(len(pool.pending))
        _drawn_when_done(win)

        plot = win.canvas.plots[1][0]
        self.assertEqual((plot.plot_title, plot.signals[1][0].color), ('Title of 1.2', '#123456'))

    def test_a_row_that_cannot_be_built_leaves_no_place_waiting(self):
        AccessHelper.pool = _PoolStub()
        win = self._two_plots()
        build_row = win._build_row

        def fails_for_the_second_row(build, waypt, signal):
            if waypt.idx == 1:
                raise ValueError("cannot build the row")
            build_row(build, waypt, signal)

        with patch.object(win, '_build_row', side_effect=fails_for_the_second_row):
            win.draw_clicked()
            _drawn_when_done(win)

        self.assertIsNone(win._drawing)
        self.assertEqual(win.canvasStack.currentWidget()._parser.pending_places, {})
        self.assertEqual(win.statusBar().currentMessage(), 'Ready.')

    def _slider_between_two_plots(self, x: str) -> MTMainWindow:
        """A window that drew, reading in the background, a plot with a slider of rows of y between two plots."""
        rows = 'np.outer(np.arange(1, 4), ${self}.data)'
        AccessHelper.pool = _PoolStub()
        win = self._main_window({'DS': ['csv'] * 3, 'Variable': [VAR2, VAR1, 'MAG-MCTB-F1:VAR3'],
                                 'Stack': ['1', '2', '3'], 'x': ['', x.format(rows=rows), ''], 'y': ['', rows, ''],
                                 'z': ['', '${self}.time[:3]', ''],
                                 'Plot type': ['PlotXY', 'PlotXYWithSlider', 'PlotXY']})
        win.draw_clicked()
        return _drawn_when_done(win)

    def _drawn_labels(self, win) -> list:
        return [signal.label for signal in win.canvasStack.currentWidget().get_signals(win.canvas) if signal.lines]

    def test_a_row_whose_x_and_y_dont_match_is_left_out_and_the_draw_goes_on(self):
        win = self._slider_between_two_plots('np.arange(np.size({rows}))')

        self.assertEqual(_status(win)[1], 'Processing|The x expression failed: it gives 33 values, and each row of y '
                                          'has 11; x needs as many values as each row of y')
        self.assertEqual(self._drawn_labels(win), [f'{VAR2}:{PULSE_ID}', f'MAG-MCTB-F1:VAR3:{PULSE_ID}'])
        self.assertIsNone(win._drawing)
        self.assertEqual(win.canvasStack.currentWidget()._parser.pending_places, {})
        self.assertEqual(win.statusBar().currentMessage(), 'Ready.')

    def test_a_row_whose_alias_others_use_is_read_for_them_whatever_its_own_x_and_y(self):
        # Its y alone doesn't fit its time, but the rows that use it read its signal, not its x and y.
        rows = {'DS': ['csv'] * 3, 'Variable': [VAR1, '${a} + 1', VAR2], 'Alias': ['a', 'b', ''],
                'Stack': ['', '1', '2'], 'y': ['${self}.data[:5]', '', '${a}.data * 2'],
                'Plot type': ['PlotXY'] * 3}
        for pool in (None, _PoolStub()):
            with self.subTest(pool=pool):
                AccessHelper.pool = pool
                win = self._main_window(rows)
                win.draw_clicked()
                _drawn_when_done(win)

                self.assertEqual(_status(win), ['Success|11 points'] * 3)
                self.assertEqual(self._drawn_labels(win), [f'b:{PULSE_ID}', f'{VAR2}:{PULSE_ID}'])

    def _import_of_a_row_out_of_the_grid(self, failure: Exception = None):
        """A window that imported, reading in the background, a workspace with a row added to the table after its
        Draw, out of the grid of the canvas saved with it; and the message box it may have shown. With `failure`,
        checking the rows raises it."""
        AccessHelper.pool = None
        source = self._two_plots()
        source.draw_clicked()
        source.sigCfgWidget.model.set_dataframe(pd.DataFrame({'DS': ['csv'] * 3, 'Variable': [VAR1, VAR2, VAR1],
                                                              'Stack': ['1.1', '1.2', '2.1'],
                                                              'Plot type': ['PlotXY'] * 3}))
        path = self._workspace_file(source.export_dict())

        AccessHelper.pool = _PoolStub()
        win = self._main_window({'DS': [], 'Variable': [], 'Stack': [], 'Plot type': []})
        with patch('mint.gui.mtMainWindow.QMessageBox') as box, ExitStack() as stack:
            if failure is not None:
                stack.enter_context(patch.object(win, '_import_row', side_effect=failure))
            win.import_json(path)
            _drawn_when_done(win)
        return win, box

    def test_an_import_that_fails_while_its_rows_are_read_says_why(self):
        win, box = self._import_of_a_row_out_of_the_grid(ValueError("a row that cannot be read"))

        self.assertIn("cannot import workspace", box.return_value.setText.call_args.args[0])
        box.return_value.exec_.assert_called_once()
        self.assertIsNone(win._drawing)

    def test_a_row_out_of_the_grid_of_the_canvas_saved_is_imported_into_the_table(self):
        win, box = self._import_of_a_row_out_of_the_grid()

        box.return_value.exec_.assert_not_called()
        self.assertEqual(win.sigCfgWidget.model.get_dataframe()['Variable'].tolist()[:3], [VAR1, VAR2, VAR1])
        self.assertEqual(sorted(_drawn_data(win)), [VAR1, VAR2])

    def test_the_copy_of_a_duplicate_is_read_ahead(self):
        AccessHelper.pool = pool = _PoolStub()
        win = self._two_plots()
        win.draw_clicked()
        _drawn_when_done(win)
        drawn = len(pool.requests)
        uid = win.sigCfgWidget.model.get_dataframe().at[0, 'uid']
        original, _ = win._find_signal_in_canvas(uid)

        with patch.object(AccessHelper, '_request_data', side_effect=AssertionError("read in the GUI thread")):
            win._on_signal_shift_requested(uid, original.name, original.data_source, str(original.pulse_nb),
                                           0.0, 2.5, True)

        self.assertEqual(len(pool.requests), drawn + 1)
        copy = win.canvas.plots[0][0].signals[1][-1]
        self.assertIsNot(copy, original)
        np.testing.assert_allclose(copy.y_data, np.asarray(original.y_data) + 2.5)

    def test_the_copy_of_a_duplicate_ends_the_progress_of_its_reads(self):
        AccessHelper.pool = _PoolStub()
        win = self._two_plots()
        win.draw_clicked()
        _drawn_when_done(win)
        uid = win.sigCfgWidget.model.get_dataframe().at[0, 'uid']
        original, _ = win._find_signal_in_canvas(uid)

        win._on_signal_shift_requested(uid, original.name, original.data_source, str(original.pulse_nb),
                                       0.0, 2.5, True)

        self.assertTrue(win._progressBar.isHidden())
        self.assertEqual(win.statusBar().currentMessage(), 'Ready.')

    def test_the_clear_cache_menu_action_reaches_the_workers(self):
        AccessHelper.pool = pool = _PoolStub()
        win = self._two_plots()
        action = next(action for action in win.findChildren(QAction) if action.text() == "Clear cache")

        with patch.object(win.da, 'clear_cache') as clear_cache:
            action.trigger()

        self.assertEqual(pool.cache_clears, 1)
        clear_cache.assert_called_once()

    def test_workspace_import_reads_each_plot_in_the_background(self):
        AccessHelper.pool = None
        source = self._two_plots()
        source.draw_clicked()
        path = self._workspace_file(source.export_dict())

        AccessHelper.pool = pool = _PoolStub()
        win = self._main_window({'DS': [], 'Variable': [], 'Stack': [], 'Plot type': []})
        with patch.object(AccessHelper, '_request_data', side_effect=AssertionError("read in the GUI thread")):
            win.import_json(path)
            _drawn_when_done(win)

        # The row that checks each signal and the signal of the workspace read the same data, once.
        self.assertEqual([sorted({params['varname'] for params in requests}) for requests in pool.requests],
                         [[VAR1], [VAR2]])
        drawn, reference = _drawn_data(win), _drawn_data(source)
        self.assertEqual(set(drawn), set(reference))
        for name in reference:
            np.testing.assert_array_equal(drawn[name], reference[name])

    def test_a_workspace_saved_without_the_signal_of_a_row_imports_each_row_with_its_own(self):
        # A workspace keeps no signal for a row that couldn't be drawn when it was saved. Matched by place, the row
        # took the signal of the next one, with its name, and the next one was left out (mint#233).
        AccessHelper.pool = None
        source = self._main_window({'DS': ['csv', 'csv'], 'Variable': [VAR1, VAR2], 'Alias': ['first', 'second'],
                                    'Stack': ['1.1', '1.1'], 'Plot type': ['PlotXY', 'PlotXY']})
        source.draw_clicked()
        workspace = source.export_dict()
        del next(iter(workspace['main_canvas']['plots'][0][0]['signals'].values()))[0]
        path = self._workspace_file(workspace)
        for pool in (None, _PoolStub()):
            with self.subTest(pool=pool):
                AccessHelper.pool = pool
                win = self._main_window({'DS': [], 'Variable': [], 'Stack': [], 'Plot type': []})
                win.import_json(path)
                _drawn_when_done(win)
                signals = win.canvasStack.currentWidget().get_signals(win.canvas)
                self.assertEqual([(signal.label, signal.name) for signal in signals],
                                 [(f'first:{PULSE_ID}', VAR1), (f'second:{PULSE_ID}', VAR2)])
                self.assertEqual(len({signal.color for signal in signals}), 2)

    def test_the_status_bar_says_ready_once_the_import_is_done(self):
        AccessHelper.pool = None
        source = self._two_plots()
        source.draw_clicked()
        path = self._workspace_file(source.export_dict())
        AccessHelper.pool = _PoolStub()
        win = self._main_window({'DS': [], 'Variable': [], 'Stack': [], 'Plot type': []})
        said = []
        win.statusBar().messageChanged.connect(said.append)

        win.import_json(path)
        _drawn_when_done(win)

        self.assertEqual([message for message in said if message == 'Ready.'], ['Ready.'])
        self.assertEqual(said[-1], 'Ready.')

    def test_the_import_shows_how_far_it_updated_the_signals(self):
        AccessHelper.pool = None
        source = self._two_plots()
        source.draw_clicked()
        path = self._workspace_file(source.export_dict())
        win = self._main_window({'DS': [], 'Variable': [], 'Stack': [], 'Plot type': []})
        progress = []
        win.sigCfgWidget.progressChanged.connect(lambda *_: progress.append(
            (win.statusBar().currentMessage(), win._progressBar.minimum(), win._progressBar.maximum())))

        win.import_json(path)

        updating = [(low, high) for message, low, high in progress if message.startswith('Updat')]
        self.assertTrue(updating)
        self.assertEqual(set(updating), {(0, 100)})

    def test_workspace_import_reads_ahead_the_ranges_the_signals_were_saved_with(self):
        AccessHelper.pool = None
        source = self._two_plots()
        source.draw_clicked()
        workspace = source.export_dict()
        # As saved after a zoom that read the data again.
        for column in workspace['main_canvas']['plots']:
            for plot in column:
                for stack in plot['signals'].values():
                    for signal in stack:
                        signal.update(ts_start=-3.0, ts_end=2.0)
        path = self._workspace_file(workspace)
        empty = {'DS': [], 'Variable': [], 'Stack': [], 'Plot type': []}
        expected = self._main_window(empty)
        expected.import_json(path)

        AccessHelper.pool = _PoolStub()
        win = self._main_window(empty)
        progress_maxima = []
        win.sigCfgWidget.progressChanged.connect(lambda _value: progress_maxima.append(win._progressBar.maximum()))
        with patch.object(AccessHelper, '_request_data', side_effect=AssertionError("read in the GUI thread")):
            win.import_json(path)
            _drawn_when_done(win)

        self.assertEqual(_drawn(win), _drawn(expected))
        self.assertEqual([len(values) for label, values in _drawn(win)], [6, 6])
        # The import counts its own progress out of 100 once the data are read (0: the bar only shows activity).
        self.assertLessEqual(set(progress_maxima), {0, 100})
        self.assertIn(100, progress_maxima)

    @staticmethod
    def _archive(asked: list) -> ExitStack:
        """Data at all times, for any range, read here or by the workers of _PoolStub: each read adds its variable and
        range to `asked`."""
        def read(**params):
            start, end = params['tsS'], params['tsE']
            asked.append((params['varname'], start, end))
            return dict(alias_map={'time': {'idx': 0, 'independent': True}, 'data': {'idx': 1}},
                        d0=np.array([start, (start + end) // 2, end], dtype='int64'), d1=np.array([1.0, 2.0, 3.0]),
                        d2=np.empty(0), d3=np.empty(0), d0_unit='', d1_unit='', d2_unit='', d3_unit='', isds=False)
        stack = ExitStack()
        stack.enter_context(patch.object(AccessHelper, '_request_data', side_effect=read))
        stack.enter_context(patch(f'{__name__}._read_in_this_thread', side_effect=read))
        return stack

    def _saved_in_relative_time(self, saved_at: int, x=None, **x_axis) -> str:
        """A workspace of two plots of the last day, saved in relative time at `saved_at` (ns since the epoch), with
        `x` in the x column of their rows and `x_axis` in the properties of their x axes."""
        AccessHelper.pool = None
        rows = {'DS': ['csv', 'csv'], 'Variable': [VAR1, VAR2], 'Stack': ['1.1', '1.2'],
                'Plot type': ['PlotXY', 'PlotXY']}
        source = self._main_window(rows if x is None else dict(rows, x=x))
        source.dataRangeSelector.import_dict({'mode': MTGenericAccessMode.RELATIVE_TIME, 'relative': 1,
                                              'base': 86400, 'auto_refresh': 5})
        with self._archive([]), patch.object(source.dataRangeSelector, 'get_time_now', lambda: saved_at):
            source.draw_clicked()
        workspace = source.export_dict()
        for column in workspace['main_canvas']['plots']:
            for plot in column:
                plot['axes'][0].update(x_axis)
        return self._workspace_file(workspace)

    def _imported_now(self, path: str, now: int, asked: list = None) -> MTMainWindow:
        win = self._main_window({'DS': [], 'Variable': [], 'Stack': [], 'Plot type': []})
        with self._archive([] if asked is None else asked), \
                patch.object(win.dataRangeSelector, 'get_time_now', lambda: now):
            win.import_json(path)
            _drawn_when_done(win)
        return win

    def test_a_workspace_saved_in_relative_time_shows_the_current_window(self):
        # Saved a week ago: the range it was saved with is neither read nor shown, only the last day from now, read
        # once by the workers for the row and the signal of the workspace.
        day, now = 86400 * 10 ** 9, int(np.datetime64('2026-11-30T12:00', 'ns').astype('int64'))
        path = self._saved_in_relative_time(now - 7 * day)
        for pool in (None, _PoolStub()):
            with self.subTest(pool=pool):
                AccessHelper.pool = pool
                asked = []
                win = self._imported_now(path, now, asked)

                self.assertEqual(set(asked), {(VAR1, now - day, now), (VAR2, now - day, now)})
                if pool is not None:
                    self.assertEqual(len({AccessHelper.request_key(params) for requests in pool.requests
                                          for params in requests}), 2)
                self.assertEqual([(plot.axes[0].begin, plot.axes[0].end) for column in win.canvas.plots
                                  for plot in column], [(now - day, now)] * 2)
                signals = win.canvasStack.currentWidget().get_signals(win.canvas)
                self.assertEqual([(signal.x_data[0], signal.x_data[-1]) for signal in signals],
                                 [(now - day, now)] * 2)

    def test_in_relative_time_the_limits_set_in_preferences_stay_as_a_draw_keeps_them(self):
        day, now = 86400 * 10 ** 9, int(np.datetime64('2026-11-30T12:00', 'ns').astype('int64'))
        limits = (now - 8 * day, now - 7 * day)
        win = self._imported_now(self._saved_in_relative_time(now - 7 * day, begin=limits[0], end=limits[1],
                                                              limits_changed=True), now)

        self.assertEqual([(plot.axes[0].begin, plot.axes[0].end) for column in win.canvas.plots for plot in column],
                         [limits] * 2)

    def test_in_relative_time_an_x_expression_leaves_its_axis_to_the_data_as_a_draw_does(self):
        # Zoomed when saved. The range of the rows would not fit an x that may not be time: the drawn data set it.
        day, now = 86400 * 10 ** 9, int(np.datetime64('2026-11-30T12:00', 'ns').astype('int64'))
        path = self._saved_in_relative_time(now - 7 * day, x=['${self}.time + 1'] * 2, begin=now - 8 * day,
                                            end=now - 7 * day)
        win = self._imported_now(path, now)

        self.assertEqual([(plot.axes[0].begin, plot.axes[0].end) for column in win.canvas.plots for plot in column],
                         [(now - day + 1, now + 1)] * 2)

    def test_in_relative_time_the_y_axes_fit_the_data_of_now_as_a_draw_does(self):
        # Saved with the data of a week ago, between 100 and 200: the data of now (1 to 3) would fall outside. The
        # second plot has its Y limits set in Preferences, which stay.
        day, now = 86400 * 10 ** 9, int(np.datetime64('2026-11-30T12:00', 'ns').astype('int64'))
        with open(self._saved_in_relative_time(now - 7 * day)) as f:
            workspace = json.load(f)
        then, limits = dict(begin=100.0, end=200.0, original_begin=100.0, original_end=200.0), (-5.0, 5.0)
        first, second = [plot for column in workspace['main_canvas']['plots'] for plot in column]
        first['axes'][1][0].update(then)
        second['axes'][1][0].update(then, begin=limits[0], end=limits[1], limits_changed=True)
        win = self._imported_now(self._workspace_file(workspace), now)

        first, second = [plot.axes[1][0] for column in win.canvas.plots for plot in column]
        self.assertTrue(0 < first.begin < 1 and 3 < first.end < 4, (first.begin, first.end))
        self.assertEqual((second.begin, second.end), limits)
        # Shown so at once, as after a Draw: no autoscale to undo.
        self.assertFalse(win.canvasStack.currentWidget().can_undo())

    def test_draw_with_worker_threads(self):
        from iplotlib.data_access import AccessPool
        AccessHelper.pool = None
        expected = self._two_plots()
        expected.draw_clicked()

        AccessHelper.pool = pool = AccessPool(1)
        self.addCleanup(pool.shutdown)
        win = self._two_plots()
        read_here = []

        def read(**params):
            if threading.current_thread() is threading.main_thread():
                read_here.append(params)
            return _read_in_this_thread(**params)

        # The workers read through the same function, in their threads.
        with patch.object(AccessHelper, '_request_data', side_effect=read):
            win.draw_clicked()
            _drawn_when_done(win)

        self.assertEqual(read_here, [])
        self.assertEqual(_status(win), _status(expected))
        drawn, reference = (win.canvasStack.currentWidget().get_signals(window.canvas) for window in (win, expected))
        self.assertEqual(len(drawn), 2)
        for signal, signal_expected in zip(drawn, reference):
            self.assertEqual(signal.label, signal_expected.label)
            self.assertEqual(signal.isDownsampled, signal_expected.isDownsampled)
            for data, data_expected in ((signal.x_data, signal_expected.x_data), (signal.y_data, signal_expected.y_data)):
                np.testing.assert_array_equal(data, data_expected)
                self.assertEqual(np.asarray(data).dtype, np.asarray(data_expected).dtype)
                self.assertEqual(getattr(data, 'unit', None), getattr(data_expected, 'unit', None))


@unittest.skipUnless(hasattr(AccessHelper, 'prefetched'), "the installed iplotlib does not read ahead")
class ReadAheadContractTest(_MainWindowTestCase):
    """Whatever the table, Draw asks the workers for every read it makes in the GUI thread
    without them, reads nothing in the GUI thread, and ends the same."""

    TABLES = {
        'plain': {'Variable': [VAR1, VAR2], 'Stack': ['1.1', '1.2']},
        'a row with no stack': {'Variable': [VAR1, VAR2], 'Stack': ['1.1', '']},
        'an expression': {'Variable': ['${%s} + ${%s}' % (VAR1, VAR2)], 'Stack': ['1.1']},
        'an alias in an expression': {'Variable': [VAR1, '${a} * 2'], 'Alias': ['a', ''], 'Stack': ['', '1.1']},
        'an expression of an expression': {'Variable': [VAR1, '${a} * 2', '${b} + 1'], 'Alias': ['a', 'b', ''],
                                           'Stack': ['', '', '1.1']},
        'x versus y': {'Variable': [VAR1, VAR2, ''], 'Alias': ['a', 'b', 'xy'],
                       'x': ['', '', '${a}.data'], 'y': ['', '', '${b}.data'], 'Stack': ['', '', '1.1']},
        'x versus y, narrower than its aliases': {'Variable': [VAR1, VAR2, ''], 'Alias': ['a', 'b', 'xy'],
                                                  'x': ['', '', '${a}.data'], 'y': ['', '', '${b}.data'],
                                                  'StartTime': ['', '', '-3'], 'EndTime': ['', '', '2'],
                                                  'Stack': ['', '', '1.1']},
        'x versus y, wider than its aliases': {'Variable': [VAR1, VAR2, ''], 'Alias': ['a', 'b', 'xy'],
                                               'x': ['', '', '${a}.data'], 'y': ['', '', '${b}.data'],
                                               'StartTime': ['-3', '-3', ''], 'EndTime': ['2', '2', ''],
                                               'Stack': ['', '', '1.1']},
        'y on a narrower alias': {'Variable': [VAR1, VAR2], 'Alias': ['a', ''], 'y': ['', '${a}.data * 2'],
                                  'StartTime': ['-3', ''], 'EndTime': ['2', ''], 'Stack': ['', '1.1']},
        'rows with ranges of their own': {'Variable': [VAR1, VAR1], 'StartTime': ['-3', ''], 'EndTime': ['2', ''],
                                          'Stack': ['1.1', '1.2']},
        'two pulses in a row': {'Variable': [VAR1], 'PulseId': [f'{PULSE_ID},{OTHER_PULSE_ID}'], 'Stack': ['1.1']},
        'one variable in two pulses': {'Variable': [VAR1, VAR1], 'PulseId': [PULSE_ID, OTHER_PULSE_ID],
                                       'Stack': ['1.1', '1.2']},
        'a variable that does not exist': {'Variable': ['NO-SUCH-VAR', VAR1], 'Stack': ['1.1', '1.2']},
        'an expression of a variable that does not exist': {'Variable': ['${NO-SUCH-VAR} + ${%s}' % VAR1],
                                                           'Stack': ['1.1']},
        'y on an alias that failed': {'Variable': ['NO-SUCH-VAR', ''], 'Alias': ['b', ''], 'y': ['', '${b}.data*2'],
                                      'Stack': ['', '1.1']},
    }

    # Tables whose only plot is left out on purpose: a row whose y uses an alias that failed draws nothing, while one
    # whose data cannot be read draws its plot empty.
    NOT_DRAWN = {'y on an alias that failed'}

    @classmethod
    def setUpClass(cls) -> None:
        cls.app = ensure_qapp()
        # The test pulse, and a second one with other values.
        cls.folder = tempfile.mkdtemp()
        pulses = os.path.join(cls.folder, 'ITER', 'MCTB-TEST')
        os.makedirs(pulses)
        data = pd.read_csv(os.path.join(CSV_DIR, 'MCTB-TEST', 'data_111.csv'))
        data.to_csv(os.path.join(pulses, 'data_111.csv'), index=False)
        data.iloc[:, 1:] += 100
        data.to_csv(os.path.join(pulses, 'data_222.csv'), index=False)
        config = os.path.join(cls.folder, 'sources.cfg')
        with open(config, 'w') as f:
            json.dump({'pulses': {'path': os.path.join(cls.folder, 'ITER').replace('\\', '/'), 'type': 'CSV'}}, f)
        AppDataAccess.initialize(config)
        AccessHelper.da = AppDataAccess.get_data_access()

    @classmethod
    def tearDownClass(cls) -> None:
        AccessHelper.da.ds_list.pop('pulses', None)
        shutil.rmtree(cls.folder)

    def _draw(self, table: dict, pool):
        rows = dict(table, **{'DS': ['pulses'] * len(table['Variable']),
                              'Plot type': ['PlotXY'] * len(table['Variable'])})
        AccessHelper.pool = pool
        ParserHelper.env.clear()
        win = self._main_window(rows)
        reads = []

        def read_in_the_gui_thread(**params):
            reads.append(AccessHelper.request_key(params))
            return _read_in_this_thread(**params)

        with patch.object(AccessHelper, '_request_data', side_effect=read_in_the_gui_thread):
            win.draw_clicked()
            _drawn_when_done(win)
        return reads, _status(win), _drawn(win)

    def test_draw_reads_everything_in_the_workers(self):
        for name, table in self.TABLES.items():
            with self.subTest(table=name):
                reads, expected_status, expected = self._draw(table, None)
                self.assertNotEqual(bool(expected), name in self.NOT_DRAWN)
                pool = _PoolStub()

                reads_in_gui_thread, status, drawn = self._draw(table, pool)

                self.assertEqual(reads_in_gui_thread, [])
                asked = {AccessHelper.request_key(params) for requests in pool.requests for params in requests}
                self.assertLessEqual(set(reads), asked)
                self.assertEqual(status, expected_status)
                self.assertEqual(drawn, expected)


class _PoolStartingStub(_PoolStub):
    """Records the data sources it is asked to start the workers of."""

    def __init__(self):
        super().__init__()
        self.prepared = []

    def prepare(self, data_source_names):
        self.prepared.append(set(data_source_names))


@unittest.skipUnless(hasattr(AccessHelper, 'pool'), "the installed iplotlib reads in the GUI thread")
class WorkersStartTest(_MainWindowTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = ensure_qapp()
        write_csv_datasource_config()
        AppDataAccess.initialize()
        AccessHelper.da = AppDataAccess.get_data_access()

    def test_the_workers_of_the_data_sources_in_the_table_start_before_the_draw(self):
        AccessHelper.pool = pool = _PoolStartingStub()

        self._main_window({'DS': ['csv', 'codacuda'], 'Variable': [VAR1, ''],
                           'Stack': ['1.1', '1.2'], 'Plot type': ['PlotXY', 'PlotXY']})
        self.app.processEvents()

        self.assertEqual(pool.prepared[-1], {'csv'})
        self.assertEqual(pool.requests, [])

    def test_a_variable_typed_in_starts_the_workers_of_its_data_source(self):
        AccessHelper.pool = pool = _PoolStartingStub()
        win = self._main_window({'DS': ['csv'], 'Variable': [''], 'Stack': ['1.1'], 'Plot type': ['PlotXY']})
        self.app.processEvents()
        model = win.sigCfgWidget.model
        before = set().union(*pool.prepared)

        model.setData(model.index(0, model._table.columns.get_loc('Variable')), VAR1, Qt.ItemDataRole.EditRole)
        self.app.processEvents()

        self.assertNotIn('csv', before)
        self.assertEqual(pool.prepared[-1], {'csv'})


class DataAccessWorkersTest(unittest.TestCase):
    def test_the_environment_variable_sets_the_number_of_workers(self):
        cases = {None: 2, '': 2, '3': 3, ' 3 ': 3, '0': 0, '8': 8, '9': 8, '-1': 0, 'two': 2, '2.5': 2}
        for value, workers in cases.items():
            with self.subTest(value=value), patch.dict(os.environ):
                os.environ.pop('MINT_DATA_ACCESS_WORKERS', None)
                if value is not None:
                    os.environ['MINT_DATA_ACCESS_WORKERS'] = value
                self.assertEqual(data_access_workers(), workers)


if __name__ == '__main__':
    unittest.main()
