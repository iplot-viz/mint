"""Ctrl+Z and Ctrl+Y, while working in the table, undo and redo its edits: what is typed in a cell, pasted, cleared,
replaced or set as pulse, rows inserted or removed, variables added from the variable search and signal sets opened or
appended. They change the table only, and only what the edit changed in it: what a Draw or the canvas changed in it
since stays, and no Draw follows. An undo or a redo that would put rows in the same place as plots moved there since
is not done. The last ten edits are kept, through a Draw; a workspace opened clears them."""

import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd
from PySide6.QtCore import QItemSelectionModel, Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QDialog, QDialogButtonBox, QFileDialog, QPushButton,
                               QTextEdit, QVBoxLayout, QWidget)
from iplotDataAccess.appDataAccess import AppDataAccess
from iplotlib.interface.iplotSignalAdapter import AccessHelper

from mint.gui.mtSignalConfigurator import MTSignalConfigurator
from mint.models.mtSignalsHistory import UNDO_LIMIT
from mint.tests.fixtures import SettingsInTempDir, write_csv_datasource_config
from mint.tests.qAppSingleton import ensure_qapp
from mint.tests.test_29_arrange_plots import VARS, _drawn_window, _plot_with, _table, layout

CLASH = "the plots have changed on the canvas since, and it would put them in the same place."

ROWS = {'DS': ['csv'] * 3, 'Variable': ['A', 'B', 'C'], 'Stack': ['1', '2', '3'], 'Comment': ['a', 'b', 'c']}


def _show(window: QWidget):
    window.show()
    window.activateWindow()
    QTest.qWaitForWindowActive(window)


def _cell(model, row: int, column: str):
    return model.index(row, model._table.columns.get_loc(column))


def _type(view: QAbstractItemView, row: int, column: str, text: str):
    """Type in a cell as the user does: F2, the text over the one it has, Enter."""
    view.setFocus()
    view.setCurrentIndex(_cell(view.model(), row, column))
    QTest.keyClick(view, Qt.Key.Key_F2)
    editor = QGuiApplication.focusObject()
    editor.selectAll()
    QTest.keyClicks(editor, text)
    QTest.keyClick(editor, Qt.Key.Key_Return)
    # The delegate writes the text once the editor has taken the Enter.
    QApplication.processEvents()


def _press(widget: QWidget, key: Qt.Key):
    QTest.keyClick(widget, key, Qt.KeyboardModifier.ControlModifier)


class TableHistoryTest(SettingsInTempDir, unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        AppDataAccess.initialize(write_csv_datasource_config())

    def setUp(self):
        # The table in a window with a button of its own, to work out of the table.
        self.window = QWidget()
        self.addCleanup(self.window.close)
        self.table = MTSignalConfigurator(data_sources=['csv'], parent=self.window)
        self.elsewhere = QPushButton('Elsewhere', self.window)
        self.window.setLayout(QVBoxLayout())
        self.window.layout().addWidget(self.table)
        self.window.layout().addWidget(self.elsewhere)
        self.window.resize(1000, 500)
        _show(self.window)
        self.model = self.table.model
        self.model.set_dataframe(pd.DataFrame(ROWS))
        self.view = self.table.item_widgets[0].view()
        self.view.setFocus()

    def _rows(self) -> list:
        return self.model._table.drop(columns=['Status', 'Output Datatype']).values.tolist()

    def _column(self, column: str) -> list:
        return self.model._table[column].tolist()

    def _select(self, *cells):
        self.view.clearSelection()
        for row, column in cells:
            self.view.selectionModel().select(_cell(self.model, row, column), QItemSelectionModel.SelectionFlag.Select)

    def test_ctrl_z_undoes_what_is_typed_in_a_cell_and_ctrl_y_types_it_again(self):
        _type(self.view, 1, 'Variable', 'B2')
        _type(self.view, 2, 'Stack', '1.2')
        typed = self._rows()

        _press(self.view, Qt.Key.Key_Z)
        self.assertEqual((self._column('Variable'), self._column('Stack')), (['A', 'B2', 'C'], ['1', '2', '3']))
        _press(self.view, Qt.Key.Key_Z)
        self.assertEqual(self._column('Variable'), ['A', 'B', 'C'])
        _press(self.view, Qt.Key.Key_Y)
        _press(self.view, Qt.Key.Key_Y)
        self.assertEqual(self._rows(), typed)

    def test_each_edit_of_the_table_is_undone_and_redone_in_one_go(self):
        scsv = os.path.join(tempfile.mkdtemp(), 'set.scsv')
        self.addCleanup(shutil.rmtree, os.path.dirname(scsv))
        pd.DataFrame({'DS': ['csv'], 'Variable': ['D'], 'Stack': ['4']}).to_csv(scsv, sep=';', index=False)

        def paste():
            QGuiApplication.clipboard().setText('X;1.1\nY;1.2')
            self._select((0, 'Variable'))
            self.table.paste_contents_from_clipboard()

        def replace():
            self.table.find_replace()
            self._select((0, 'Variable'), (2, 'Variable'))
            self.table._find_replace_dialog.find_input.setText('A')
            self.table._find_replace_dialog.replace_input.setText('Z')
            self.table._find_replace_dialog.replace_button.click()

        def editor_mode():
            self._select((2, 'Comment'))
            self.table.open_editor_mode()
            dialog = next(dialog for dialog in self.table.findChildren(QDialog)
                          if dialog.windowTitle() == 'Editor mode' and dialog.isVisible())
            dialog.findChild(QTextEdit).setPlainText('new comment')
            dialog.findChild(QDialogButtonBox).accepted.emit()

        def opened(on_open):
            with patch.object(QFileDialog, 'getOpenFileName', return_value=(scsv, '')):
                on_open()

        edits = {
            'Insert rows': lambda: (self._select((1, 'Variable')), self.table.insert_empty_rows(True)),
            'Remove rows': lambda: (self._select((0, 'Variable'), (1, 'Stack')), self.table.remove_row()),
            'Clear cells': lambda: (self._select((0, 'Variable'), (2, 'Stack')), self.table.delete_contents()),
            'Paste': paste,
            'Set pulse': lambda: (self._select((1, 'Variable')), self.table.append_pulse(['ITER:MCTB-TEST/111'])),
            'Replace': replace,
            'Editor mode': editor_mode,
            'Add variables': lambda: self.table.selectVarDialog.cmd_finish.emit(
                pd.DataFrame({'DS': ['csv'], 'Variable': ['V']})),
            'Open signal set': lambda: opened(self.table.on_import),
            'Append signal set': lambda: opened(self.table.on_append),
        }
        for name, edit in edits.items():
            with self.subTest(name):
                self.model.set_dataframe(pd.DataFrame(ROWS))
                self.table._history.clear()
                before = self._rows()
                edit()
                after = self._rows()

                self.table.undo()
                undone = self._rows()
                self.table.redo()

                self.assertNotEqual(after, before)
                self.assertEqual((undone, self._rows(), self.table._history.count()), (before, after, 1))

    def test_a_row_removed_comes_back_where_it_was_with_all_it_had(self):
        self.model.setData(_cell(self.model, 1, 'Status'), 'Success|10 points', Qt.ItemDataRole.DisplayRole)
        self.model._table_fails.iloc[1, 1] = 1
        table, fails = self.model._table.copy(), self.model._table_fails.copy()
        self._select((1, 'Variable'))
        self.table.remove_row()

        _press(self.view, Qt.Key.Key_Z)

        pd.testing.assert_frame_equal(self.model._table, table)
        pd.testing.assert_frame_equal(self.model._table_fails, fails)

    def test_the_row_that_typing_in_the_last_row_adds_goes_with_the_undo(self):
        self.model.set_dataframe(pd.DataFrame({'DS': ['csv'], 'Variable': ['']}))
        _type(self.view, 0, 'Variable', 'A')
        self.assertEqual(self.model.rowCount(), 2)

        _press(self.view, Qt.Key.Key_Z)

        self.assertEqual((self.model.rowCount(), self._column('Variable')), (1, ['']))

    def test_what_changed_in_the_table_since_an_edit_stays_when_it_is_undone(self):
        _type(self.view, 1, 'Variable', 'B2')
        self._select((2, 'Variable'))
        self.table.remove_row()
        # A plot moved on the canvas (the last row then adds one after it), a Draw, a sort: the table changes without
        # an edit.
        self.model.setData(_cell(self.model, 1, 'Stack'), '4', Qt.ItemDataRole.EditRole)
        self.model.setData(_cell(self.model, 1, 'Status'), 'Success|10 points', Qt.ItemDataRole.DisplayRole)
        self.model.sort(self.model._table.columns.get_loc('Variable'), Qt.SortOrder.DescendingOrder)

        _press(self.view, Qt.Key.Key_Z)
        _press(self.view, Qt.Key.Key_Z)

        self.assertEqual(list(zip(self._column('Variable'), self._column('Stack'), self._column('Status'))),
                         [('B', '4', 'Success|10 points'), ('C', '3', ''), ('A', '1', ''), ('', '', '')])

    def test_an_edit_is_not_undone_while_a_plot_moved_since_has_the_place_of_its_rows(self):
        # The plot of A moved on the canvas to the place of B, which a remove took out: B would join it.
        messages = []
        self.table.statusChanged.connect(messages.append)
        self._select((1, 'Variable'))
        self.table.remove_row()
        self.model.setData(_cell(self.model, 0, 'Stack'), '2', Qt.ItemDataRole.EditRole)

        _press(self.view, Qt.Key.Key_Z)
        refused = list(zip(self._column('Variable'), self._column('Stack')))
        # The plot of A taken back on the canvas: the edit is undone.
        self.model.setData(_cell(self.model, 0, 'Stack'), '1', Qt.ItemDataRole.EditRole)
        _press(self.view, Qt.Key.Key_Z)

        self.assertEqual((refused, messages),
                         ([('A', '2'), ('C', '3')], [f"Can't undo 'Remove rows' in the table: {CLASH}"]))
        self.assertEqual(self._column('Variable'), ['A', 'B', 'C'])

    def test_an_edit_is_not_redone_while_a_plot_moved_since_has_the_place_it_gives_its_rows(self):
        messages = []
        self.table.statusChanged.connect(messages.append)
        _type(self.view, 1, 'Stack', '4')
        _press(self.view, Qt.Key.Key_Z)
        self.model.setData(_cell(self.model, 0, 'Stack'), '4', Qt.ItemDataRole.EditRole)

        _press(self.view, Qt.Key.Key_Y)

        self.assertEqual((self._column('Stack'), messages),
                         (['4', '2', '3'], [f"Can't redo 'Edit' in the table: {CLASH}"]))

    def test_the_status_a_draw_writes_during_an_edit_stays_when_it_is_undone(self):
        # The window lets the events run while the table is busy: a Draw reading in the background writes then.
        self.table.busy.connect(lambda: self.model.setData(_cell(self.model, 0, 'Status'), 'Success|10 points',
                                                           Qt.ItemDataRole.DisplayRole))
        self._select((0, 'Variable'))
        self.table.delete_contents()

        _press(self.view, Qt.Key.Key_Z)

        self.assertEqual((self._column('Variable')[0], self._column('Status')[0]), ('A', 'Success|10 points'))

    def test_ctrl_z_pressed_while_the_table_is_busy_with_an_edit_undoes_nothing(self):
        _type(self.view, 1, 'Variable', 'B2')
        # The window lets the events run while the table is busy: a Ctrl+Z pressed meanwhile comes then.
        self.table.busy.connect(self.table.undo)
        self._select((0, 'Variable'))
        self.table.delete_contents()
        self.table.busy.disconnect(self.table.undo)

        _press(self.view, Qt.Key.Key_Z)
        _press(self.view, Qt.Key.Key_Z)

        self.assertEqual(self._column('Variable'), ['A', 'B', 'C'])

    def test_the_rows_of_a_workspace_that_share_a_uid_come_back_in_their_place(self):
        self.model._table['uid'] = ['same', 'same', 'other']
        self._select((0, 'Variable'))
        self.table.remove_row()

        _press(self.view, Qt.Key.Key_Z)

        self.assertEqual(self._column('Variable'), ['A', 'B', 'C'])

    def test_the_last_ten_edits_are_kept(self):
        for value in range(UNDO_LIMIT + 1):
            _type(self.view, 0, 'Comment', str(value))

        for _ in range(UNDO_LIMIT + 1):
            _press(self.view, Qt.Key.Key_Z)

        self.assertEqual(self._column('Comment')[0], '0')

    def test_ctrl_z_in_a_cell_being_edited_is_for_its_text(self):
        _type(self.view, 1, 'Variable', 'B2')
        self.view.setCurrentIndex(_cell(self.model, 0, 'Variable'))
        QTest.keyClick(self.view, Qt.Key.Key_F2)
        line = QGuiApplication.focusObject()
        QTest.keyClicks(line, 'X')

        _press(line, Qt.Key.Key_Z)

        self.assertEqual((line.text(), self._column('Variable')[1]), ('A', 'B2'))

    def test_ctrl_z_while_a_cell_is_being_edited_from_a_list_undoes_nothing(self):
        _type(self.view, 1, 'Variable', 'B2')
        self.view.setCurrentIndex(_cell(self.model, 0, 'DS'))
        QTest.keyClick(self.view, Qt.Key.Key_F2)
        self.assertEqual(self.view.state(), QAbstractItemView.State.EditingState)

        _press(QGuiApplication.focusObject(), Qt.Key.Key_Z)

        self.assertEqual(self._column('Variable')[1], 'B2')

    def test_ctrl_z_out_of_the_table_undoes_nothing_of_it(self):
        _type(self.view, 1, 'Variable', 'B2')
        self.elsewhere.setFocus()

        _press(self.elsewhere, Qt.Key.Key_Z)

        self.assertEqual(self._column('Variable')[1], 'B2')

    def test_a_workspace_opened_clears_the_edits(self):
        _type(self.view, 1, 'Variable', 'B2')

        self.table.import_dict(self.table.export_dict())
        _press(self.view, Qt.Key.Key_Z)

        self.assertEqual(self._column('Variable'), ['A', 'B2', 'C'])


class TableHistoryOfDrawnTableTest(unittest.TestCase):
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

    def _window(self, stacks: list):
        win = _drawn_window(self, stacks)
        _show(win)
        return win, win.sigCfgWidget.item_widgets[0].view()

    @staticmethod
    def _drawn(win) -> list:
        return [id(signal) for column in win.canvas.plots for plot in column if plot is not None
                for stack in plot.signals.values() for signal in stack]

    def test_an_edit_is_undone_after_a_draw_without_drawing(self):
        win, view = self._window(['1', '2'])
        _type(view, 1, 'Variable', VARS[2])
        win.draw_clicked()
        drawn = self._drawn(win)

        with patch.object(win, 'draw_clicked') as draw:
            _press(view, Qt.Key.Key_Z)

        self.assertEqual(([variable for variable, *_ in _table(win)], draw.call_count, self._drawn(win)),
                         (VARS[:2], 0, drawn))

    @unittest.skipUnless(layout is not None, "the installed iplotlib does not move plots")
    def test_a_row_span_typed_is_undone_with_the_plots_it_moved_down(self):
        win, view = self._window(['1', '2'])
        before = _table(win)
        _type(view, 0, 'Row span', '2')
        self.assertEqual(_table(win), [(VARS[0], '1', '2', ''), (VARS[1], '3', '', '')])

        _press(view, Qt.Key.Key_Z)

        self.assertEqual(_table(win), before)

    @unittest.skipUnless(layout is not None, "the installed iplotlib does not move plots")
    def test_a_row_span_is_not_undone_while_the_plots_moved_on_the_canvas_since_have_its_places(self):
        # Undone, the plots it moved down would go back to rows the canvas gave others: VAR1 and VAR2 would share a
        # plot. Once the canvas takes its move back, the row span is undone.
        win, view = self._window(['1', '2', '3'])
        before = _table(win)
        _type(view, 0, 'Row span', '2')
        win.draw_clicked()
        win.canvasStack.currentWidget()._apply_arrangement('Move plot', layout.moved(win.canvas,
                                                                                     _plot_with(win, VARS[2]), 0, 0))
        QApplication.processEvents()
        moved = _table(win)

        _press(view, Qt.Key.Key_Z)
        refused, message = _table(win), win.statusBar().currentMessage()
        win.undo()
        QApplication.processEvents()
        _press(view, Qt.Key.Key_Z)

        self.assertEqual((refused, message), (moved, f"Can't undo 'Edit' in the table: {CLASH}"))
        self.assertEqual(_table(win), before)


if __name__ == '__main__':
    unittest.main()
