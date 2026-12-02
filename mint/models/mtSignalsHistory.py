# Description: The undo and redo of the edits of the signals table.

from contextlib import contextmanager
import typing

import pandas as pd
from PySide6.QtCore import QObject
from PySide6.QtGui import QUndoCommand, QUndoStack

from mint.models.mtSignalsModel import MTSignalsModel

# The edits that can be undone, the oldest going first.
UNDO_LIMIT = 10
# What a Draw writes in a row: an edit undone or redone leaves it as the last Draw left it.
DRAWN_COLUMNS = ('Status', 'Output Datatype')


class _Side(typing.NamedTuple):
    """The table before or after an edit: the key of each of its rows in order, the rows that only this side has, with
    the marks of their cells, and the cells that the edit changed in the other rows, by key and column."""
    order: pd.Index
    rows: pd.DataFrame
    fails: pd.DataFrame
    cells: typing.Dict[str, typing.Dict[str, str]]

    def restore(self, model: MTSignalsModel, other: '_Side'):
        model.restore_rows(other.rows.index, self.rows, self.fails, self.order, self.cells)


class _Edit(QUndoCommand):
    """An edit of the table, done already: undo gives the rows it changed what they had before it, redo what they had
    after it."""

    def __init__(self, text: str, model: MTSignalsModel, before: _Side, after: _Side):
        super().__init__(text)
        self._model, self._before, self._after = model, before, after
        self._done = True

    @classmethod
    def between(cls, text: str, model: MTSignalsModel, before: typing.Tuple[pd.DataFrame, pd.DataFrame],
                after: typing.Tuple[pd.DataFrame, pd.DataFrame]) -> typing.Optional['_Edit']:
        """The edit from the snapshot `before` to the snapshot `after` of the model, or None if nothing changed."""
        (table_before, fails_before), (table_after, fails_after) = before, after
        only_before = table_before.index.difference(table_after.index, sort=False)
        only_after = table_after.index.difference(table_before.index, sort=False)
        both = table_before.index.intersection(table_after.index, sort=False)
        columns = [column for column in table_before.columns if column not in DRAWN_COLUMNS]
        old, new = table_before.loc[both, columns], table_after.loc[both, columns]
        differ = (old != new) & ~(old.isna() & new.isna())
        cells_before, cells_after = {}, {}
        for key, row in differ[differ.any(axis=1)].iterrows():
            changed = list(row.index[row.to_numpy(dtype=bool)])
            cells_before[key] = old.loc[key, changed].to_dict()
            cells_after[key] = new.loc[key, changed].to_dict()
        if only_before.empty and only_after.empty and not cells_before:
            return None
        before = _Side(table_before.index, table_before.loc[only_before], fails_before.loc[only_before], cells_before)
        after = _Side(table_after.index, table_after.loc[only_after], fails_after.loc[only_after], cells_after)
        return cls(text, model, before, after)

    def undo(self):
        self._before.restore(self._model, self._after)

    def redo(self):
        # QUndoStack.push() redoes the edit it takes, which is done already.
        if self._done:
            self._done = False
        else:
            self._after.restore(self._model, self._before)


class MTSignalsHistory(QUndoStack):
    """The last edits of the table, for Ctrl+Z and Ctrl+Y. An edit is all that changes in the table from its start to
    its end, with what the change sets off, as the plots below a Row span that move down. Undoing it changes only the
    rows and cells that it changed, so what else changed in the table since (plots moved on the canvas, a Draw) stays;
    a Draw keeps the history."""

    def __init__(self, model: MTSignalsModel, parent: QObject = None):
        super().__init__(parent)
        self.setUndoLimit(UNDO_LIMIT)
        self._model = model
        self._depth = 0  # edits started and not ended: one within another is part of it
        self._text = ''
        self._before = None

    def begin(self, text: str):
        """An edit starts: what changes in the table until it ends can be undone in one go."""
        self._depth += 1
        if self._depth == 1:
            self._text, self._before = text, self._model.snapshot()

    def end(self):
        self._depth -= 1
        if self._depth == 0:
            edit = _Edit.between(self._text, self._model, self._before, self._model.snapshot())
            self._before = None
            if edit is not None:
                self.push(edit)

    @contextmanager
    def edit(self, text: str):
        """What changes in the table within is one edit, called `text`."""
        self.begin(text)
        try:
            yield
        finally:
            self.end()

    # Not in the middle of an edit: the events run while the table is busy with one, a Ctrl+Z pressed meanwhile too.
    def undo(self):
        if self._depth == 0:
            super().undo()

    def redo(self):
        if self._depth == 0:
            super().redo()
