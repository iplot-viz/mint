# Description: The undo and redo of the edits of the signals table.

from contextlib import contextmanager
import itertools
import typing

import pandas as pd
from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QUndoCommand, QUndoStack

from mint.models.mtSignalsModel import MTSignalsModel, exp_stack

# The edits that can be undone, the oldest going first.
UNDO_LIMIT = 10
# What a Draw writes in a row: an edit undone or redone leaves it as the last Draw left it.
DRAWN_COLUMNS = ('Status', 'Output Datatype')
# Where a row puts its signal on the canvas.
PLACE_COLUMNS = ('Stack', 'Row span', 'Col span')

# The Stack, Row span and Col span of each row of the table, by key.
Layout = typing.Dict[str, typing.Tuple[str, str, str]]


def _text(value) -> str:
    return '' if pd.isna(value) else str(value)


def _layout(table: pd.DataFrame) -> Layout:
    """The layout of a snapshot of the table (see MTSignalsModel.snapshot)."""
    places = table.reindex(columns=list(PLACE_COLUMNS)).map(_text)
    return dict(zip(places.index, places.itertuples(index=False, name=None)))


def _span(text: str) -> int:
    return int(text) if text.strip().isdigit() and int(text) > 0 else 1


def _together(layout: Layout) -> typing.Set[frozenset]:
    """The pairs of rows that a layout puts in the same place: in one plot, or in plots over each other."""
    plots = {}
    for key, (stack, row_span, col_span) in layout.items():
        found = exp_stack.match(stack.strip())
        if found is None:
            continue
        row, col, stack_id = (int(group or 1) for group in found.groups())
        if min(row, col, stack_id) < 1:
            continue
        keys, rows, cols = plots.get((row, col), ((), 1, 1))
        plots[row, col] = (keys + (key,), max(rows, _span(row_span)), max(cols, _span(col_span)))
    pairs = {frozenset(pair) for keys, _, _ in plots.values() for pair in itertools.combinations(keys, 2)}
    for ((row, col), (keys, rows, cols)), ((row2, col2), (keys2, rows2, cols2)) in \
            itertools.combinations(plots.items(), 2):
        if row < row2 + rows2 and row2 < row + rows and col < col2 + cols2 and col2 < col + cols:
            pairs.update(frozenset((key, key2)) for key in keys for key2 in keys2)
    return pairs


class _Side(typing.NamedTuple):
    """The table before or after an edit: the key of each of its rows in order, the rows that only this side has, with
    the marks of their cells, the cells that the edit changed in the other rows, by key and column, and its layout."""
    order: pd.Index
    rows: pd.DataFrame
    fails: pd.DataFrame
    cells: typing.Dict[str, typing.Dict[str, str]]
    layout: Layout

    def restore(self, model: MTSignalsModel, other: '_Side'):
        model.restore_rows(other.rows.index, self.rows, self.fails, self.order, self.cells)

    def clashes(self, other: '_Side', now: Layout) -> bool:
        """Whether going back to this side from the table as it is now would put rows in the same place that are not
        there now, nor were on this side: plots moved on the canvas since, or dropped on it, took their places."""
        back = {key: places for key, places in now.items() if key not in other.rows.index}
        back.update((key, self.layout[key]) for key in self.rows.index)
        for key, cells in self.cells.items():
            if key in back:
                back[key] = tuple(_text(cells[column]) if column in cells else places
                                  for column, places in zip(PLACE_COLUMNS, back[key]))
        return not (_together(back) - _together(now)) <= _together(self.layout)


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
        before = _Side(table_before.index, table_before.loc[only_before], fails_before.loc[only_before], cells_before,
                       _layout(table_before))
        after = _Side(table_after.index, table_after.loc[only_after], fails_after.loc[only_after], cells_after,
                      _layout(table_after))
        return cls(text, model, before, after)

    def undo_clashes(self, now: Layout) -> bool:
        return self._before.clashes(self._after, now)

    def redo_clashes(self, now: Layout) -> bool:
        return self._after.clashes(self._before, now)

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
    a Draw keeps the history. An undo or a redo that would put rows in the same place as others moved there since is
    not done (see refused)."""

    #: An undo or a redo not done, with why.
    refused = Signal(str)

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
        if self._depth == 0 and self.canUndo():
            if self.command(self.index() - 1).undo_clashes(_layout(self._model.snapshot()[0])):
                self.refused.emit(f"Can't undo '{self.undoText()}' in the table: {_CLASH}")
            else:
                super().undo()

    def redo(self):
        if self._depth == 0 and self.canRedo():
            if self.command(self.index()).redo_clashes(_layout(self._model.snapshot()[0])):
                self.refused.emit(f"Can't redo '{self.redoText()}' in the table: {_CLASH}")
            else:
                super().redo()


_CLASH = "the plots have changed on the canvas since, and it would put them in the same place."
