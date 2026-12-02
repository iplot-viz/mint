# Description: A light-weight translation of a dataframe to benefit QTableView
# Author: Piotr Mazur
# Changelog:
#  Sept 2021: Refactored ui design classes [Jaswant Sai Panchumarti]

from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
import json
import pandas as pd
import typing
import re
import uuid

from PySide6.QtCore import QAbstractItemModel, QMimeData, QModelIndex, Qt
from PySide6.QtGui import QBrush, QColor

from iplotProcessing.common import InvalidExpression
from iplotlib.core import SignalXY, SignalContour
from iplotlib.interface.iplotSignalAdapter import IplotSignalAdapter, Result, ParserHelper, Stage
from iplotProcessing.tools import Parser

from mint.gui.mtErrorCatalog import ErrorCatalog
from mint.models.utils import mtBlueprintParser as mtBP
from mint.models.utils.mtExpressionCheck import call_problem, misfit, why_failed, why_rejected, without_values
from mint.tools.table_parser import get_value, str_to_arr

from iplotDataAccess.appDataAccess import AppDataAccess

import iplotLogging.setupLogger as setupLog

logger = setupLog.get_logger(__name__)


@dataclass
class Waypoint:
    idx: int = -1
    col_num: int = -1
    row_num: int = -1
    col_span: int = -1
    row_span: int = -1
    stack_num: int = -1
    signal_stack_id: int = -1
    ts_start: int = -1
    ts_end: int = -1
    func: typing.Callable = None
    args: list = None
    kwargs: dict = None

    def __str__(self):
        return f"c:{self.col_num}|r:{self.row_num}|sn:{self.stack_num}|si:{self.signal_stack_id}"


exp_stack = re.compile(r'(\d+)(?:[.](\d+))?(?:[.](\d+))?$')

# The most rows or columns a plot spans: the largest Row span or Col span the table accepts.
MAX_SPAN = 10

# The time columns as a row's Status names them.
TIME_NAMES = {'StartTime': 'start time', 'EndTime': 'end time'}

# The x, y and z expressions that read a signal as it is.
DEFAULT_EXPRESSIONS = {'x': IplotSignalAdapter.x_expr, 'y': IplotSignalAdapter.y_expr, 'z': IplotSignalAdapter.z_expr}


def _said(check: typing.Callable[..., str], *args) -> str:
    """What a check of an expression says; '' if the check itself fails, and the expression is then judged as it was
    before there was one."""
    try:
        return check(*args)
    except Exception:
        logger.warning("Could not tell what is wrong with an expression of the table", exc_info=True)
        return ""


def _runs(rows: typing.List[int]) -> typing.List[typing.Tuple[int, int]]:
    """The first row and the number of rows of each run of consecutive rows in `rows`, in ascending order."""
    runs = []
    for row in sorted(rows):
        if runs and runs[-1][0] + runs[-1][1] == row:
            runs[-1] = (runs[-1][0], runs[-1][1] + 1)
        else:
            runs.append((row, 1))
    return runs


class MTSignalsModel(QAbstractItemModel):
    SignalRole = Qt.ItemDataRole.UserRole + 10

    ROWUID_COLNAME = 'uid'
    PULSE_COLNAME = 'PulseId'

    def __init__(self, blueprint: dict = mtBP.DEFAULT_BLUEPRINT, parent=None):

        super().__init__(parent)
        self._red_brush = QBrush(QColor('red'))
        self._orange_brush = QBrush(QColor('orange'))
        # Readable on red and on orange, whichever the palette.
        self._black_brush = QBrush(QColor('black'))

        self._entity_attribs = None
        column_names = list(mtBP.get_column_names(blueprint))

        self._blueprint = blueprint

        # When true, do not emit `dataChanged` in `setData`. That signal brings `setData` to its knees.
        self._fast_mode = False
        mtBP.parse_raw_blueprint(self._blueprint)

        self._table = pd.DataFrame(columns=column_names)
        self._table_fails = pd.DataFrame(columns=column_names)
        self._row_reasons = {}  # table row (from 1) -> why a cell of it can't be used
        self._signal_stack_ids = defaultdict(lambda: defaultdict(lambda: defaultdict(int)))
        self._alias_list = set()
        self._alias_checked = False

        self.data_sources = AppDataAccess.da.get_connected_data_source_names()
        self.aliases = []

    @property
    def blueprint(self) -> dict:
        return self._blueprint

    def index(self, row: int, column: int, parent: QModelIndex = QModelIndex()) -> QModelIndex:
        return self.createIndex(row, column)

    def parent(self, child: QModelIndex) -> QModelIndex:
        return QModelIndex()

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        # A table: its cells have no children of their own. Find & Replace asks with None.
        return 0 if parent is not None and parent.isValid() else self._table.index.size

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent is not None and parent.isValid() else self._table.columns.size

    def data(self, index: QModelIndex, role: int = ...):
        if not index.isValid():
            return None
        if role == Qt.ItemDataRole.DisplayRole:
            value = self._table.iat[index.row(), index.column()]
            column_name = self._table.columns[index.column()]
            if column_name == "Comment" and isinstance(value, str) and len(value) > 40:
                return value[:40] + "..."
            return value
        if role == Qt.ItemDataRole.DisplayRole or role == Qt.ItemDataRole.EditRole:
            return self._table.iat[index.row(), index.column()]
        if role == Qt.ItemDataRole.BackgroundRole:
            fail_value = self._table_fails.iat[index.row(), index.column()]
            # Value 0 corresponds to a correct cell, in the colours of the view.
            # Value 1 corresponds to a main error.
            # Value 2 corresponds to a secondary error resulting from a main error.
            if fail_value == 0:
                return None
            elif fail_value == 1:
                return self._red_brush
            else:
                return self._orange_brush
        if role == Qt.ItemDataRole.ForegroundRole:
            return None if self._table_fails.iat[index.row(), index.column()] == 0 else self._black_brush
        if role == Qt.ItemDataRole.ToolTipRole:
            column_name = self._table.columns[index.column()]
            if column_name == "Comment":
                return self._table.iat[index.row(), index.column()]

        return None

    def _row_status_message(self, row: int) -> str:
        if 'Status' not in self._table.columns:
            return ""
        return str(self._table.iat[row, self._table.columns.get_loc('Status')] or "")

    def error_info_for_cell(self, index: QModelIndex) -> typing.Optional[dict]:
        if not index.isValid():
            return None
        fail_value = self._table_fails.iat[index.row(), index.column()]
        column_name = self._table.columns[index.column()]
        if fail_value == 0 and column_name != "Status":
            return None
        # Status bypasses the check above; skip success rows so they don't hit the "Error" fallback.
        if column_name == "Status" and not (self._table_fails.loc[index.row()].values > 0).any():
            return None
        status_msg = self._row_status_message(index.row())
        if not status_msg:
            return None
        entry = ErrorCatalog.instance().match(status_msg)
        if entry:
            return {
                'title': entry['title'],
                'explanation': ErrorCatalog.format_for_popup(entry),
                'anchor': entry.get('manual_anchor'),
            }
        result, _, reason = status_msg.partition('|')
        if result in (Result.INVALID, Stage.PROC) and reason:
            return {'title': 'Row not drawn', 'explanation': f"{reason}. Fix it and Draw again.",
                    'anchor': 'cat-validation' if result == Result.INVALID else 'cat-processing'}
        return {
            'title': 'Error',
            'explanation': status_msg,
            'anchor': None,
        }

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole):
        if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal:
            try:
                return self._table.columns[section]
            except IndexError:
                return "N/A"

    @contextmanager
    def activate_fast_mode(self):
        try:
            self._fast_mode = True
            yield None
        finally:
            self._fast_mode = False
            self.layoutChanged.emit()

    def setData(self, index: QModelIndex, value: typing.Any, role: int = ..., is_downsampled: bool = False) -> bool:
        if not index.isValid():
            return False
        row = index.row()
        column = index.column()
        col_name = self._table.columns[column]

        if role != Qt.ItemDataRole.EditRole and role != Qt.ItemDataRole.DisplayRole:
            return False

        if col_name != 'Comment':
            # Filter actual and literal newline/tab on interactive edit
            if not self._fast_mode and isinstance(value, str):
                # replace real CR/LF and tabs
                value = value.replace('\r\n', ' ').replace('\r', ' ')
                value = value.replace('\n', ' ').replace('\t', ' ')
                # replace literal backslash sequences
                value = value.replace('\\n', ' ').replace('\\t', ' ')
                # collapse multiple spaces
                value = re.sub(r' +', ' ', value)
        else:
            # For Comment: preserve newlines, cap at 1000 chars
            if isinstance(value, str):
                value = value[:1000]

        if isinstance(value, str):
            value = value.strip()
            if ',' in value:
                # replaces "" with '' if value has , in it.
                value = value.replace('"', "'")

        if row + 1 >= self._table.index.size:
            self.insertRows(row + 1, 1, QModelIndex())

        # Indicate if the signal is downsampled or not
        if is_downsampled:
            self._table.iloc[row, column] = value + '|Downsampled'
        else:
            self._table.iloc[row, column] = value

        if not self._fast_mode:
            self.dataChanged.emit(self.createIndex(row, column), self.createIndex(row, column))

        return True

    def flags(self, index: QModelIndex) -> Qt.ItemFlag:
        if index.isValid():
            if self._table.columns[index.column()] != 'Status' and self._table.columns[
                index.column()] != 'Output Datatype':
                return Qt.ItemFlag.ItemIsEditable | Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEnabled | \
                    Qt.ItemFlag.ItemIsDragEnabled
            else:
                return Qt.ItemFlag.ItemIsEnabled
        return Qt.ItemFlag.NoItemFlags

    def mimeTypes(self) -> typing.List[str]:
        return ['text/plain']

    def mimeData(self, indexes: typing.List[QModelIndex]) -> QMimeData:
        """The variables of the rows dragged, one per line: the canvas takes the rows the view selects."""
        mime = QMimeData()
        rows = sorted({index.row() for index in indexes if index.isValid()})
        mime.setText('\n'.join(str(self._table['Variable'].iloc[row]) for row in rows))
        return mime

    def insertRows(self, row: int, count: int, parent: QModelIndex = QModelIndex()) -> bool:
        # Qt's last row is inclusive; one more, or a layout change while the rows go in, can leave views behind.
        # A layout change follows once they are in, not while they go in: what waits for a complete table (the
        # data access workers) listens to it.
        self.beginInsertRows(parent, row, row + count - 1)

        for new_row in range(row, row + count):
            # Create empty row
            data = [["" for _ in range(self._table.columns.size)]]
            data_fails = [[0 for _ in range(self._table.columns.size)]]
            empty_row = pd.DataFrame(data=data, columns=self._table.columns)
            col_data_source = mtBP.get_column_name(self.blueprint, 'DataSource')
            col_plot_type = mtBP.get_column_name(self.blueprint, 'PlotType')
            empty_row_fails = pd.DataFrame(data=data_fails, columns=self._table.columns)
            # Set default Datasource
            empty_row.loc[0, col_data_source] = self.blueprint.get('DataSource').get('default')
            # Set default PlotType
            empty_row.loc[0, col_plot_type] = self.blueprint.get('PlotType').get('default')
            # Generate uid
            empty_row.loc[0, self.ROWUID_COLNAME] = str(uuid.uuid4())
            self._table = pd.concat([self._table.iloc[:new_row], empty_row, self._table.iloc[new_row:]]).reset_index(
                drop=True)
            self._table_fails = pd.concat(
                [self._table_fails.iloc[:new_row], empty_row_fails, self._table_fails.iloc[new_row:]]).reset_index(
                drop=True)

        self.endInsertRows()
        self.layoutAboutToBeChanged.emit()
        self.layoutChanged.emit()

        return super().insertRows(row, count, parent=parent)

    def removeRows(self, row: int, count: int, parent: QModelIndex = QModelIndex()) -> bool:
        self.beginRemoveRows(parent, row, row + count - 1)

        try:
            self._table = self._table.drop(list(range(row, row + count)), axis=0).reset_index(drop=True)
            self._table_fails = self._table_fails.drop(list(range(row, row + count)), axis=0).reset_index(drop=True)
            success = True
        except KeyError:
            success = False

        self.endRemoveRows()
        if success:
            self.layoutAboutToBeChanged.emit()
            self.layoutChanged.emit()

        return success

    def pulse_column(self) -> typing.Optional[int]:
        columns = list(self._table.columns)
        return columns.index(self.PULSE_COLNAME) if self.PULSE_COLNAME in columns else None

    def pulses_in_table(self) -> typing.List[str]:
        """Pulse identifiers typed in the PulseId column, in row order."""
        if self.pulse_column() is None:
            return []
        pulses = []
        for cell in self._table[self.PULSE_COLNAME]:
            if isinstance(cell, str):
                pulses.extend(str_to_arr(cell) or [])
        return pulses

    def data_sources_in_table(self) -> typing.Set[str]:
        """The data sources of the rows that name a variable."""
        col_data_source = mtBP.get_column_name(self.blueprint, 'DataSource')
        col_variable = mtBP.get_column_name(self.blueprint, 'Variable')
        if col_data_source not in self._table.columns or col_variable not in self._table.columns:
            return set()
        return {data_source for data_source, variable in zip(self._table[col_data_source], self._table[col_variable])
                if isinstance(data_source, str) and data_source and isinstance(variable, str) and variable.strip()}

    def get_dataframe(self):
        filtered_rows = self._table[self._table.iloc[:, 1:-5].any(axis=1)]
        if not filtered_rows.empty:
            max_idx = filtered_rows.index[-1]
            return self._table[:max_idx + 1]
        else:
            return pd.DataFrame(columns=self._table.columns)

    def remove_empty_rows(self):
        columns = ['Variable', 'Stack', 'Row span', 'Col span', 'Envelope', 'Alias', 'PulseId', 'StartTime', 'EndTime',
                   'x', 'y', 'z', 'Plot type', 'Status']
        self._table = self._table[(self._table[columns].isnull().sum(1) + (self._table[columns] == "").sum(1)) < 14]

    def accommodate(self, df: pd.DataFrame):
        # Accommodate for unknown columns in df.
        columns = list(mtBP.get_column_names(self._blueprint))
        for df_column_name in df.columns:
            if df_column_name not in columns:
                if df_column_name == self.ROWUID_COLNAME:
                    # Generate missing UID
                    df.insert(df.columns.size, self.ROWUID_COLNAME, [str(uuid.uuid4()) for _ in range(df.index.size)])
                else:
                    logger.warning(f"{df_column_name} is not a valid column name.")
                    if df_column_name in self._blueprint.keys():
                        df.rename({df_column_name: mtBP.get_column_name(self._blueprint, df_column_name)}, axis=1,
                                  inplace=True)
                    elif df_column_name.lower() in columns:
                        df.rename({df_column_name: df_column_name.lower()}, axis=1, inplace=True)
                    elif df_column_name.upper() in columns:
                        df.rename({df_column_name: df_column_name.upper()}, axis=1, inplace=True)
                    elif df_column_name.capitalize() in columns:
                        df.rename({df_column_name: df_column_name.capitalize()}, axis=1, inplace=True)
                    else:
                        logger.warning(f"{df_column_name} is not possible to convert the column name.")
                        df.drop(df_column_name, axis=1, inplace=True)
        return df

    def set_dataframe(self, df: pd.DataFrame):
        old_size = self.rowCount()
        self.removeRows(0, old_size)
        new_size = df.index.size
        self.insertRows(0, new_size)

        df = self.accommodate(df)

        # Force blueprint to have uid column
        if not self._blueprint.get(self.ROWUID_COLNAME):
            self._blueprint[self.ROWUID_COLNAME] = {
                "code_name": "uid",
                "default": "",
                "label": "uid",
                "type_name": "str",
                "type": str
            }
        columns = list(mtBP.get_column_names(self._blueprint))

        for c, col_name in enumerate(columns):
            if col_name in df.columns:
                self._table.iloc[:df.index.size, c] = df.loc[:, col_name]
            else:
                logger.debug(f"{col_name} is not present in given dataframe.")
                continue

    def append_dataframe(self, df: pd.DataFrame):
        if df.empty:
            return
        df = self.accommodate(df)
        df['uid'] = [str(uuid.uuid4()) for _ in range(len(df.index))]

        # Create False for fails table
        df_fails = pd.DataFrame(data=0, index=range(df.shape[0]), columns=self._table_fails.columns)

        # Check if last row is empty
        if self._table.empty or self._table.iloc[-1:, 1:-5].any(axis=1).item():
            self._table = pd.concat([self._table, df], ignore_index=True).fillna('')
            self.insertRows(len(self._table), 1, QModelIndex())
            self._table_fails = pd.concat([self._table_fails, df_fails], ignore_index=True)
            self.insertRows(len(self._table_fails), 1, QModelIndex())
        else:
            self._table = pd.concat([self._table[:-1], df, self._table[-1:]], ignore_index=True).fillna('')
            self._table_fails = pd.concat([self._table_fails[:-1], df_fails, self._table_fails[-1:]],
                                          ignore_index=True)

        self.layoutChanged.emit()

    def row_keys(self) -> pd.Index:
        """A key for each row that a sort, or rows added or removed around it, keep: its uid, and how many rows above
        have the same, as the rows of some workspaces do."""
        uids = self._table[self.ROWUID_COLNAME].astype(str)
        return pd.Index(uids + '#' + uids.groupby(uids).cumcount().astype(str))

    def snapshot(self) -> typing.Tuple[pd.DataFrame, pd.DataFrame]:
        """A copy of the rows and of the marks of their cells, by row key (see restore_rows)."""
        table, fails = self._table.copy(), self._table_fails.copy()
        table.index = fails.index = self.row_keys()
        return table, fails

    def restore_rows(self, take: typing.Collection[str], rows: pd.DataFrame, fails: pd.DataFrame,
                     order: typing.Sequence[str], cells: typing.Dict[str, typing.Dict[str, str]]):
        """Undo or redo an edit of the table (see MTSignalsHistory): the rows of the keys in `take` go, `rows` come back
        with the marks of their cells in `fails`, each after the row it followed in `order` (the keys of the table they
        come from), and the cells in `cells`, by key and column, take back their text. A row taken out since, by an edit
        that is not undone, stays out, and the other cells keep what was changed in them since."""
        keys = list(self.row_keys())
        for first, count in reversed(_runs([row for row, key in enumerate(keys) if key in take])):
            self.removeRows(first, count)
        present = set(self.row_keys())
        runs, run, follows = [], [], None  # rows that come back together, after the row they follow
        for key in order:
            if key in present:
                if run:
                    runs.append((follows, run))
                    run = []
                follows = key
            elif key in rows.index:
                run.append(key)
        if run:
            runs.append((follows, run))
        for follows, run in runs:
            first = list(self.row_keys()).index(follows) + 1 if follows is not None else 0
            self.insertRows(first, len(run))
            self._table.iloc[first:first + len(run)] = rows.loc[run, self._table.columns].to_numpy()
            self._table_fails.iloc[first:first + len(run)] = fails.loc[run, self._table_fails.columns].to_numpy()
        where = {key: row for row, key in enumerate(self.row_keys())}
        changed = [(where[key], column) for _, run in runs for key in run for column in (0, self.columnCount() - 1)]
        for key, texts in cells.items():
            if key in where:
                for column, text in texts.items():
                    self._table.iat[where[key], self._table.columns.get_loc(column)] = text
                    changed.append((where[key], self._table.columns.get_loc(column)))
        if changed:
            rows_changed, columns_changed = zip(*changed)
            self.dataChanged.emit(self.index(min(rows_changed), min(columns_changed)),
                                  self.index(max(rows_changed), max(columns_changed)))

    def export_dict(self) -> dict:
        # 1. blueprint defines columns..
        output = dict()
        output.update({'blueprint': mtBP.remove_type_info(self.blueprint)})
        # 2. table
        output.update({'table': json.loads(self.get_dataframe().to_json(orient='values'))})
        return output

    def import_dict(self, input_dict: dict):
        # 1. blueprint defines columns..
        try:
            temp_blueprint = mtBP.parse_raw_blueprint(input_dict['blueprint'])
            if not temp_blueprint.get("PulseNumber").get("label"):
                temp_blueprint.get("PulseNumber").update({"label": "PulseId"})
        except KeyError:
            temp_blueprint = self.blueprint
        # 2. table
        column_names = list(mtBP.get_column_names(temp_blueprint))
        self._entity_attribs = list(mtBP.get_code_names(temp_blueprint))
        if 'table' in input_dict:
            raw = input_dict['table']
        elif 'variables_table' in input_dict:
            raw = input_dict['variables_table']
        else:
            raise Exception('No variables table in workspace!')

        df = pd.DataFrame(raw, dtype=str)
        df.columns = column_names[:df.shape[1]]
        df = df.reindex(columns=column_names, fill_value='')

        if not df.empty:
            self.set_dataframe(df)

    def export_json(self):
        return json.dumps(self.export_dict())

    def import_json(self, input_file):
        self.import_dict(json.loads(input_file))

    def check_alias_fetch(self):
        self._alias_checked = True

        table = self._table[self._table['Stack'] != ""]
        p = Parser()
        for row in range(table.shape[0]):
            for col in ['Variable', 'x', 'y', 'z']:
                variable = p.get_var_expression(table.iloc[row][col])
                if variable:
                    for var in variable:
                        if var != 'self':
                            self._alias_list.add(var)

    def fetches_row(self, row_idx: int) -> bool:
        """Whether update_signal_data(..., fetch_data=True) reads the data of the row."""
        if not self._alias_checked:
            self.check_alias_fetch()

        alias = self._table.at[row_idx, mtBP.get_column_name(self._blueprint, 'Alias')]
        stack_val = self._table.at[row_idx, mtBP.get_column_name(self._blueprint, 'Stack')]
        # Rows with no stack are read only when another row's processing uses their alias
        return bool(stack_val) or alias in self._alias_list

    def _used_by_other_rows(self, row_idx: int) -> bool:
        """Whether rows that are drawn use the alias of the row: they read its signal, so it must not fail for its own
        x and y, which they don't use."""
        alias = self._table.at[row_idx, mtBP.get_column_name(self._blueprint, 'Alias')]
        return bool(alias) and alias in self._alias_list

    def aliases_used_in_xyz(self) -> set:
        """Aliases a row uses in its x, y or z column: parsing that row checks whether the row of the alias failed
        to read."""
        return {alias for _, row in self._table.iterrows()
                for alias in ParserHelper.get_dependencies([row['x'], row['y'], row['z']])}

    def update_signal_data(self, row_idx: int, signal: IplotSignalAdapter, fetch_data=False):
        with self.activate_fast_mode():
            model_idx = self.createIndex(row_idx, self._table.columns.get_loc('Status'))
            signal.status_info.reset()
            self.setData(model_idx, str(signal.status_info), Qt.ItemDataRole.DisplayRole)

            if fetch_data:
                if not self.fetches_row(row_idx):
                    logger.debug(f"Row {row_idx} skipped (no stack and its alias is not referenced)")
                    return

                self.setData(model_idx, Result.BUSY, Qt.ItemDataRole.DisplayRole)
                signal.get_data()
                self._fail_without_values(signal)
                if not self._used_by_other_rows(row_idx):
                    self._fail_misfit(signal)

                # Check Signal status
                if signal.status_info.result == 'Fail':
                    # If variable is not valid we have two cases:
                    #   1) Incorrect name
                    #   2) No data in that interval
                    # An x, y or z expression that can't be evaluated marks its own cell instead.
                    index = self._table.index[self._table['uid'] == signal.uid].tolist()
                    column = getattr(signal.status_info, 'expression', '') or 'Variable'
                    self._table_fails.loc[index, column] = 1

            self.setData(model_idx, self._status_of(signal), Qt.ItemDataRole.DisplayRole, signal.isDownsampled)

            # Update Output Datatype column after data is fetched
            output_dtype_col = mtBP.get_column_name(self._blueprint, 'OutputDatatype')
            if output_dtype_col in self._table.columns:
                dtype_idx = self.createIndex(row_idx, self._table.columns.get_loc(output_dtype_col))
                output_dtype_str = self._get_signal_output_datatype(signal)
                self.setData(dtype_idx, output_dtype_str, Qt.ItemDataRole.DisplayRole)

    @staticmethod
    def _fail_without_values(signal: IplotSignalAdapter):
        """A signal read but computed with nothing to draw, as an expression gave a tuple instead of an array, fails as
        other expressions that fail: its row says which and what it gave."""
        try:
            status = signal.status_info
            if status.result != Result.SUCCESS or status.num_points or not len(signal.data_store[0]):
                return
            column, gives = without_values(signal, DEFAULT_EXPRESSIONS)
            if column:
                signal.set_proc_fail(f"the {column} expression failed: {gives}", expression=column)
        except Exception:
            logger.debug("Could not tell why a signal has nothing to draw", exc_info=True)

    @staticmethod
    def _fail_misfit(signal: IplotSignalAdapter):
        """A signal whose x and y can't be drawn together fails as other expressions that fail, rather than when its
        plot is drawn: its row says why and is left out, and the other plots are drawn. The x is to change, unless
        only the y has an expression."""
        try:
            status = signal.status_info
            if status.result != Result.SUCCESS or getattr(signal, 'envelope', False):
                return
            own = {key: getattr(signal, f'{key}_expr', '') not in ('', DEFAULT_EXPRESSIONS[key]) for key in ('x', 'y')}
            column = 'y' if own['y'] and not own['x'] else 'x'
            said = misfit(getattr(signal, 'plot_type', ''), signal.x_data, signal.y_data, column,
                          x_is_time=not own['x'])
            if said:
                signal.set_proc_fail(f"the {column} expression failed: {said}", expression=column)
        except Exception:
            logger.debug("Could not check that the x and y of a signal can be drawn together", exc_info=True)

    @staticmethod
    def _status_of(signal: IplotSignalAdapter) -> str:
        """The Status of a row once read; for a row whose computing failed, which expression and what it said."""
        status = signal.status_info
        if status.result == Result.FAIL and status.stage == Stage.PROC:
            return f"{Stage.PROC}|{why_failed(getattr(status, 'expression', ''), status.msg)}"
        return str(status)

    def _get_signal_output_datatype(self, signal: IplotSignalAdapter) -> str:
        """Get a string representation of the signal's output data type."""
        if hasattr(signal, 'y_data') and signal.y_data is not None and len(signal.y_data) > 0:
            return f"{signal.y_data.dtype}"
        return ""

    @contextmanager
    def init_create_signals(self):
        try:
            self._signal_stack_ids.clear()
            self.aliases.clear()
            yield None
        finally:
            self._signal_stack_ids.clear()

    def _invalid(self, table_row: int, reason: str):
        """Logs why a cell can't be used, and keeps the first reason of the row for its Status."""
        logger.warning(f"Table row [{table_row}]: {reason}")
        self._row_reasons.setdefault(table_row, reason)

    def _invalid_status(self, row_idx: int) -> str:
        """The Status of a row that can't be drawn: why."""
        reason = self._row_reasons.get(row_idx + 1)
        return f"{Result.INVALID}|{reason}" if reason else Result.READY

    def _expression_problem(self, parser: Parser, expression: str) -> typing.Optional[str]:
        """None for an x, y or z expression that can be evaluated; else why it can't, '' when that can't be said. What
        would fail for certain once computed, as a function given arguments it doesn't take, is said before."""
        known = parser.supported_members
        try:
            parser.set_expression(expression)
        except InvalidExpression as e:
            return _said(why_rejected, expression, str(e), known, self._table['Alias'])
        if not parser.is_valid:
            return _said(why_rejected, expression, "", known, self._table['Alias'])
        return _said(call_problem, expression, known) or None

    def create_signals(self, row_idx: int, stack) -> typing.Iterator[Waypoint]:
        signal_params = dict()
        self._row_reasons.pop(row_idx + 1, None)
        # Initialize attributes for Waypoint
        col_num = row_num = col_span = row_span = stack_num = ts_start = ts_end = -1

        for i, parsed_row in enumerate(
                self._parse_series(self._table.loc[row_idx], self._table_fails.loc[row_idx], row_idx + 1, stack)):
            # With copy-on-write (pandas 3) the row of fails the parse marks is a copy of the one in the table.
            self._table_fails.loc[row_idx] = parsed_row[1]

            signal_params.update(mtBP.construct_params_from_series(self.blueprint, parsed_row[0]))
            errors = any(parsed_row[1] > 0)
            # A row with an invalid cell isn't drawn: its Status says why.
            status_col = mtBP.get_column_name(self.blueprint, 'Status')
            sc = self._table.columns.get_loc(status_col)
            if errors:
                self._table.iat[row_idx, sc] = self._invalid_status(row_idx)
                status_idx = self.createIndex(row_idx, sc)
                self.dataChanged.emit(status_idx, status_idx)

            if i == 0:  # grab these from the first row we encounter
                if errors:  # Do not draw Plots containing errors
                    stack_val = ''
                else:
                    stack_val = signal_params.get('stack_val')
                stack_m = exp_stack.match(stack_val)

                if stack_m:
                    stack_groups = stack_m.groups()
                    row_num = int(stack_groups[0])
                    col_num = int(stack_groups[1] or '1')
                    stack_num = int(stack_groups[2] or '1')

                    bad_stack = col_num == 0 or row_num == 0 or stack_num == 0
                else:
                    bad_stack = True

                if bad_stack:
                    # In this case, the signal will only be created if there are no errors
                    stack_num = 1
                    col_num = row_num = 0
                    if errors:
                        logger.warning(f'Errors encountered during signal creation')
                        return
                    else:
                        # Message for status
                        logger.warning(f'Ignored wrong stack value: {stack_val}')

                col_span = signal_params.get('col_span') or 1
                row_span = signal_params.get('row_span') or 1
                ts_start = signal_params.get('ts_start')
                ts_end = signal_params.get('ts_end')

            if signal_params['plot_type'] == 'PlotXY' or signal_params['plot_type'] == 'PlotXYWithSlider' or \
                    signal_params['plot_type'] == 'PlotImage':
                signal_class = SignalXY
            elif signal_params['plot_type'] == 'PlotContour' or signal_params['plot_type'] == 'PlotContourWithSlider':
                signal_class = SignalContour
            else:
                continue

            waypoint = Waypoint(row_idx,
                                col_num,
                                row_num,
                                col_span,
                                row_span,
                                stack_num,
                                self._signal_stack_ids[col_num][row_num][stack_num],
                                ts_start,
                                ts_end,
                                func=mtBP.construct_signal,
                                args=[self.blueprint],
                                kwargs={'signal_class': signal_class, **signal_params}
                                )

            self._signal_stack_ids[col_num][row_num][stack_num] += 1
            yield waypoint

    def _resolve_relative_pulse(self, pulse, ds_name, default_value=None, table_row=None):
        """Resolve a relative pulse number (0 = last, -N = N-th previous) to its
        concrete pulse for the given data source. Non-relative or unresolvable
        pulses are returned unchanged."""
        pulse_parts = pulse.rsplit("/", 1)
        pulse_num_str = pulse_parts[-1] if len(pulse_parts) > 1 else pulse
        try:
            n = int(pulse_num_str)
        except ValueError:
            return pulse
        if n > 0 or ds_name not in self.data_sources:
            return pulse
        ds = AppDataAccess.da.get_data_source(ds_name)
        prefix = pulse_parts[0] + "/" if len(pulse_parts) > 1 else ""
        if not prefix and default_value and default_value != '' and default_value != ['']:
            global_pulse = default_value[0] if isinstance(default_value, list) else default_value
            global_parts = str(global_pulse).rsplit("/", 1)
            if len(global_parts) > 1:
                prefix = global_parts[0] + "/"
        search = prefix + "*" if prefix else "*:*/*"
        all_pulses = ds.get_pulses_df(pattern=search)
        if all_pulses.empty:
            return pulse
        df_idx = n - 1
        if abs(df_idx) > len(all_pulses):
            logger.warning(
                f"Requested pulse '{pulse_num_str}' but only {len(all_pulses)} "
                f"pulse(s) available in category '{prefix or '*'}' "
                f"in the table row [{table_row}]")
            return pulse
        return str(all_pulses.iloc[df_idx]['Pulse'])

    def _parse_series(self, inp: pd.Series, fls: pd.Series, table_row, stack) -> typing.Iterator[pd.Series]:
        with self.activate_fast_mode():
            out = dict()

            for k, v in self._blueprint.items():
                if k.startswith('$'):
                    continue

                column_name = mtBP.get_column_name(self._blueprint, k)
                default_value = v.get('default')
                if not default_value:
                    if column_name == 'uid':
                        default_value = str(uuid.uuid4())
                    elif default_value is None:
                        default_value = ""
                out.update({column_name: default_value})

                type_func = v.get('type')
                if not callable(type_func):
                    continue

                # Override global values with locals for fields with 'override' attribute
                if v.get('override'):
                    if column_name == 'PulseId':
                        value = get_value(inp, column_name, type_func)
                        override_global = value is not None
                        if override_global:
                            plus_pattern = re.compile(r"\+\((.*)\)")
                            minus_pattern = re.compile(r"-\((.*)\)")

                            # Lists to store the elements corresponding to every pattern
                            elements = [[], [], []]

                            # Iterate over the list and classify the elements
                            for element in value:
                                match_plus = plus_pattern.match(element)
                                match_minus = minus_pattern.match(element)
                                if match_plus:
                                    pulse = match_plus.group(1)
                                    idx = 0
                                elif match_minus:
                                    pulse = match_minus.group(1)
                                    idx = 1
                                else:
                                    pulse = element
                                    idx = 2

                                # Resolve special pulse numbers (0 = last, -N = N-th previous)
                                pulse = self._resolve_relative_pulse(pulse, inp['DS'], default_value, table_row)

                                # Check each pulse
                                if inp['DS'] in self.data_sources:
                                    if not AppDataAccess.da.get_data_source(inp['DS']).get_pulses_df(
                                            pattern=pulse).empty:
                                        elements[idx].append(pulse)
                                        fls[column_name] = 0
                                    else:
                                        fls[column_name] = 1
                                        self._invalid(table_row, f"Pulse {pulse} isn't in {inp['DS']}")
                                        break
                                else:
                                    fls[column_name] = 1
                                    self._invalid(table_row, f"Pulse {pulse} isn't in {inp['DS']}")
                                    break

                            if len(elements[2]) == 0:
                                # Remove pulses from global
                                value = [i.strip() for i in default_value if i.strip() and i.strip() not in elements[1]]
                                # Add pulses from global
                                value.extend([i for i in elements[0] if i not in value])
                                # If there are no pulses set default list
                                if len(value) == 0:
                                    if default_value == '':
                                        value = default_value
                                    else:
                                        value = ['']
                            else:
                                # Use resolved pulses (handles 0/-1 special values)
                                value = elements[2]

                        else:
                            value = default_value
                            # Check for empty pulse
                            if not (default_value == '' or default_value == ['']):
                                value = [pulse for pulse in value if pulse.strip()]
                            fls[column_name] = 0

                    else:
                        # Dates case
                        is_date = False
                        value = get_value(inp, column_name, type_func)

                        # None value and not pulses
                        if value is None and not out['PulseId']:
                            # Check if None is caused by empty cell or invalid cell
                            if inp[column_name] == '':
                                fls[column_name] = 0
                            else:
                                fls[column_name] = 1
                                self._invalid(table_row, f"The {TIME_NAMES[column_name]} isn't a date like "
                                                         "2026-01-31T08:00:00")
                            value = default_value

                        # None value but there are pulses
                        elif value is None and out['PulseId']:
                            if inp[column_name] == '':
                                fls[column_name] = 0
                            else:
                                fls[column_name] = 1
                                self._invalid(table_row, f"With a pulse, the {TIME_NAMES[column_name]} is relative to "
                                                         "it, like -5")

                            if default_value == '':
                                if column_name == 'StartTime':
                                    value = 0
                                # In case of EndTime keep None
                            else:
                                is_date |= bool(default_value > (1 << 53))
                                if is_date:
                                    if column_name == 'StartTime':
                                        value = 0
                                    else:
                                        value = None
                                else:
                                    value = default_value

                        # There is a value but not pulses
                        elif value is not None and not out['PulseId']:
                            is_date |= bool(value > (1 << 53))
                            if is_date:
                                # Keep value
                                fls[column_name] = 0
                            else:
                                value = default_value
                                fls[column_name] = 1
                                self._invalid(table_row, f"Without a pulse, the {TIME_NAMES[column_name]} is a date "
                                                         "like 2026-01-31T08:00:00")

                        # There is a value and pulses
                        elif value is not None and out['PulseId']:
                            is_date |= bool(value > (1 << 53))
                            if is_date:
                                if column_name == 'StartTime':
                                    value = 0
                                else:
                                    value = None
                                fls[column_name] = 1
                                self._invalid(table_row, f"With a pulse, the {TIME_NAMES[column_name]} is relative to "
                                                         "it, like -5")
                            else:
                                # keep value
                                fls[column_name] = 0

                        # Check chronology of dates
                        if column_name == 'EndTime' and value:
                            # Check if there are no errors in the cells corresponding to the dates
                            if value <= out['StartTime'] or fls['StartTime'] == 1 or fls[column_name] == 1:
                                fls[column_name] = 1
                                fls['StartTime'] = 1
                                self._invalid(table_row, "The end time isn't after the start time")
                            else:
                                fls[column_name] = 0
                                fls['StartTime'] = 0
                else:
                    if k == 'DataSource':  # Do not read default value when parsing an already filled in table
                        value = get_value(inp, column_name, type_func)
                        if value == '':
                            fls[column_name] = 1
                            self._invalid(table_row, "The data source is missing")
                        else:
                            if value in self.data_sources:
                                fls[column_name] = 0
                            else:
                                fls[column_name] = 1
                                self._invalid(table_row, f"The data source {value} isn't available here "
                                                         f"({', '.join(self.data_sources)})")
                    else:
                        value = get_value(inp, column_name, type_func) or default_value

                        # Checks of the different cases
                        p = Parser()

                        # Variable
                        if column_name == 'Variable':
                            fls[column_name] = 0

                        # Stack
                        elif column_name == 'Stack':
                            if value == '':
                                fls[column_name] = 0
                            elif value in stack:
                                fls[column_name] = 1
                                self._invalid(table_row, "Contour plots and plots with a slider can't share a stack")
                            else:
                                if exp_stack.match(value):
                                    fls[column_name] = 0
                                else:
                                    fls[column_name] = 1
                                    self._invalid(table_row, "The stack isn't a number like 1, 1.2 or 1.2.1")

                        # Row Span - Col Span
                        elif column_name == 'Row span' or column_name == 'Col span':
                            if value <= 0:
                                fls[column_name] = 1
                                value = 1
                                self._invalid(table_row, f"The {column_name.lower()} is at least 1")
                            elif value == 1:
                                if inp[column_name] == '1' or inp[column_name] == '':
                                    fls[column_name] = 0
                                else:
                                    fls[column_name] = 1
                                    self._invalid(table_row, f"The {column_name.lower()} isn't a number")
                            elif value > MAX_SPAN:
                                fls[column_name] = 1
                                value = 1
                                self._invalid(table_row, f"The {column_name.lower()} is {MAX_SPAN} at most")
                            else:
                                # Keep value
                                fls[column_name] = 0

                        # Envelope
                        elif column_name == 'Envelope':
                            if value and inp[column_name] == '1':
                                fls[column_name] = 0
                            else:
                                # In case of no envelope, just 0 or '' is considered valid
                                if inp[column_name] == '0' or inp[column_name] == '':
                                    fls[column_name] = 0
                                else:
                                    fls[column_name] = 1
                                    self._invalid(table_row, "The envelope is 1 to show it, or 0 or empty to hide it")

                        # Alias
                        elif column_name == 'Alias':
                            if value != '':
                                if value not in self.aliases:
                                    self.aliases.append(value)
                                    fls[column_name] = 0
                                else:
                                    # Repeated alias
                                    fls[column_name] = 1
                                    self._invalid(table_row, f"Another row already uses the alias {value}")
                            else:
                                # Check if there is variable name
                                if inp['Variable'] == "" and any(inp[exp] != "" for exp in ["x", "y", "z"]):
                                    fls[column_name] = 1
                                    self._invalid(table_row, "A row without a variable needs an alias")
                                else:
                                    fls[column_name] = 0

                        # X - Y - Z
                        elif column_name == 'x' or column_name == 'y' or column_name == 'z':
                            problem = self._expression_problem(p, value)
                            if problem is None:
                                fls[column_name] = 0
                            else:
                                fls[column_name] = 1
                                self._invalid(table_row, f"The {column_name} expression can't be evaluated" +
                                              (f": {problem}" if problem else ""))

                        # Plot Type
                        elif column_name == 'Plot type':
                            if value not in ['PlotXY', 'PlotContour', 'PlotXYWithSlider', 'PlotContourWithSlider']:
                                fls[column_name] = 1
                                self._invalid(table_row, f"{value} isn't a plot type")
                            else:
                                fls[column_name] = 0

                out.update({column_name: value})

            # Check dependencies
            dependencies = ParserHelper.get_dependencies([inp['x'], inp['y'], inp['z']])
            s = self._table['Alias']
            for val in dependencies:
                if val != out['Alias'] and val in s.values:  # Only variables that are defined with an alias
                    index = s[s == val].index[0]
                    # Search if there is an error in the corresponding row of the fails table
                    if any(self._table_fails.loc[index].values > 0):
                        for expr in ['x', 'y', 'z']:
                            marker_in_pos = out[expr].find(Parser.marker_in)
                            marker_out_pos = out[expr].find(Parser.marker_out)
                            var = out[expr][marker_in_pos + len(Parser.marker_in):marker_out_pos]
                            if var == val:
                                fls[expr] = 2  # Secondary error
                                self._invalid(table_row, f"The {expr} expression uses {val}, whose row has an error")

            for k, v in out.items():
                if isinstance(v, list) and len(v) > 0:
                    for member in v:
                        serie = out.copy()
                        serie.update({k: member})
                        # Checks if there is more than one pulseId to change de uid of the signal
                        if "uid" in out and len(v) > 1:
                            # append pulse nb to uid to make it unique
                            serie['uid'] = str(uuid.uuid5(uuid.UUID(serie['uid']), member))
                        yield pd.Series(serie), fls
                    break
            else:
                yield pd.Series(out), fls

    def sort(self, column: int, order: Qt.SortOrder = Qt.SortOrder.AscendingOrder) -> None:
        """
        Sort the model by the given column index and order.
        Empty values always pushed to the bottom, rest by column as string.
        The cells marked with an error, and the indexes the views hold, move with their rows.
        """
        # Determine the column name from the DataFrame
        col_name = self._table.columns[column]
        ascending = (order == Qt.SortOrder.AscendingOrder)

        # Notify views that layout is about to change
        self.layoutAboutToBeChanged.emit()

        # Convert everything to string before flag (homogenize)
        col_as_str = self._table[col_name].astype(str)
        self._table['_empty_flag'] = (col_as_str.isna() | (col_as_str == '')).astype(int)
        self._table['_row'] = range(len(self._table))

        self._table.sort_values(
            by=['_empty_flag', col_name],
            ascending=[True, ascending],
            inplace=True,
            ignore_index=True
        )

        self._table.drop(columns=['_empty_flag'], inplace=True)
        # Where each row was before the sort.
        rows = self._table.pop('_row').to_numpy()
        self._table_fails = self._table_fails.iloc[rows].reset_index(drop=True)
        moved = {int(old): new for new, old in enumerate(rows)}
        indexes = self.persistentIndexList()
        self.changePersistentIndexList(indexes, [self.index(moved[index.row()], index.column()) for index in indexes])
        self.layoutChanged.emit()

    def export_information(self):
        # Discard if the stack is empty or processing columns are used
        table = self._table[self._table['Stack'] != ""]
        errors = []

        xyz_mask = ~(table[['x', 'y', 'z']] == "").all(axis=1)
        if xyz_mask.any():
            skipped = self._format_skipped(table[xyz_mask])
            errors.append(f"Processing in x/y/z columns is not supported for export "
                          f"({xyz_mask.sum()} signal(s) skipped: {skipped})")

        time_mask = ~(table[['StartTime', 'EndTime']] == "").all(axis=1)
        if time_mask.any():
            skipped = self._format_skipped(table[time_mask])
            errors.append(f"Custom StartTime/EndTime is not supported for export "
                          f"({time_mask.sum()} signal(s) skipped: {skipped})")

        # Filter table
        filter_table = table[
            (table[['x', 'y', 'z']] == "").all(axis=1) &
            (table[['StartTime', 'EndTime']] == "").all(axis=1)
            ]

        # Filter column variable for processing due to for the moment is discarded
        p = Parser()
        mask = []
        expr_signals = []
        for _, row in filter_table.iterrows():
            p.set_expression(row['Variable'])
            if p.is_valid:
                expr_signals.append(row)
            mask.append(not p.is_valid)

        if expr_signals:
            skipped = self._format_skipped(pd.DataFrame(expr_signals))
            errors.append(f"Processing expression in Variable column is not supported for export "
                          f"({len(expr_signals)} signal(s) skipped: {skipped})")

        result_table = filter_table[mask]

        return result_table, errors

    @staticmethod
    def _format_skipped(rows, limit: int = 5) -> str:
        labels = []
        for _, row in rows.iterrows():
            alias = str(row.get('Alias', '') or '').strip()
            variable = str(row.get('Variable', '') or '').strip()
            labels.append(alias or variable or '<unnamed>')
        if len(labels) > limit:
            return ", ".join(labels[:limit]) + f", ... (+{len(labels) - limit} more)"
        return ", ".join(labels)
