# Description: A generic signal item viewer. Supports QTableView and QTreeView with options for columns.
# Author: Jaswant Panchumarti

import json
from typing import Optional, Type, Union
from functools import partial

from PySide6.QtCore import QAbstractItemModel, QModelIndex, Qt, QEvent, Signal
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import QAbstractItemView, QCheckBox, QMenu, QTableView, QTreeView, QVBoxLayout, QWidget, \
    QWidgetAction, QAbstractButton

from iplotWidgets.sizing import FontScaledView
from mint.gui.mtAppearance import blend
from mint.models.mtSignalsModel import MTSignalsModel


class _FontScaledTableView(FontScaledView, QTableView):
    # Before and after an editor writes its text in the model: what that sets off is part of the edit.
    commitStarted = Signal()
    commitFinished = Signal()

    def commitData(self, editor: QWidget):
        self.commitStarted.emit()
        try:
            super().commitData(editor)
        finally:
            self.commitFinished.emit()


class _FontScaledTreeView(FontScaledView, QTreeView):
    pass


# The rows follow the application font, as the tables of iplotWidgets do.
_FONT_SCALED_VIEWS = {QTableView: _FontScaledTableView, QTreeView: _FontScaledTreeView}


class MTSignalItemView(QWidget):
    def __init__(self, title='SignalView',
                 view_type: Union[Type[QTableView], Type[QTreeView]] = QTableView,
                 parent: Optional[QWidget] = None, f: Qt.WindowType = Qt.WindowType.Widget):
        super().__init__(parent=parent, f=f)
        self.setWindowTitle(title)
        self.setLayout(QVBoxLayout())

        self._view = _FONT_SCALED_VIEWS.get(view_type, view_type)(parent=self)
        self._set_style_sheet()

        self._menu = QMenu('', self)
        self._actions = []  # to avoid unexpected deletion of c++ actions

        self.layout().addWidget(self._view)

    def _set_style_sheet(self):
        # The grid between Base and Text: the Mid of some palettes is as light as Base, which hid the cells.
        palette = self.palette()
        grid = blend(palette.color(QPalette.ColorRole.Base), palette.color(QPalette.ColorRole.Text), 0.3).name()
        self._view.setStyleSheet(f"""
            QTableView, QTreeView {{ background: palette(Base); gridline-color: {grid}; }}
            QTableView::viewport, QTreeView::viewport {{ background: palette(Base); }}
            QTableView::item, QTreeView::item {{ color: palette(Text); }}
            QTableView::item:selected, QTreeView::item:selected {{
                background: palette(Highlight); color: palette(HighlightedText); }}
            QHeaderView::section {{ background: palette(Window); color: palette(WindowText); border: 0; padding: 0.25em 0.5em; }}
            QTableCornerButton::section {{ background: palette(Window); border: 0; }}
        """)

    def view(self) -> QAbstractItemView:
        return self._view

    def header_menu(self) -> QMenu:
        return self._menu

    def set_model(self, model: QAbstractItemModel):
        self._view.setModel(model)
        if isinstance(self._view, FontScaledView):
            self._view.apply_font_metrics()

        # remove old actions.
        for act in self._actions:
            if act is not None:
                self._menu.removeAction(act)
        self._actions.clear()

        # add new actions and keep a reference on python side.
        for column in range(model.columnCount(QModelIndex())):
            column_name = model.headerData(column, Qt.Orientation.Horizontal, Qt.ItemDataRole.DisplayRole)
            if column_name == MTSignalsModel.ROWUID_COLNAME:
                self.toggle_column(column, False)
                self._actions.append(None)  # None for keep aligned index
            else:
                cbox = QCheckBox(column_name, self._menu)
                cbox.setChecked(True)
                act = QWidgetAction(self._menu)
                act.setDefaultWidget(cbox)
                cbox.toggled.connect(partial(self.toggle_column, column))
                self._actions.append(act)

        # fill menu with actions
        for act in self._actions:
            if act is not None:
                self._menu.addAction(act)
        self._menu.setContentsMargins(5, 0, 0, 0)

    def toggle_column(self, column: int, state: bool):
        if state:
            self._view.showColumn(column)
            self._view.resizeColumnsToContents()
        else:
            self._view.hideColumn(column)

    def model(self):
        return self._view.model()

    def export_dict(self) -> dict:
        options = dict()
        for column in range(self.model().columnCount(QModelIndex())):
            column_name = self.model().headerData(column, Qt.Orientation.Horizontal, Qt.ItemDataRole.DisplayRole)
            if column_name == MTSignalsModel.ROWUID_COLNAME:
                continue
            act = self._actions[column]
            if isinstance(act, QWidgetAction):
                dw = act.defaultWidget()
                if isinstance(dw, QAbstractButton):
                    options.update({column_name: dw.isChecked()})
        return options

    def import_dict(self, options: dict):
        for column in range(self.model().columnCount(QModelIndex())):
            column_name = self.model().headerData(column, Qt.Orientation.Horizontal, Qt.ItemDataRole.DisplayRole)
            if column_name == MTSignalsModel.ROWUID_COLNAME:
                continue
            act = self._actions[column]
            if isinstance(act, QWidgetAction):
                dw = act.defaultWidget()
                if isinstance(dw, QAbstractButton):
                    dw.setChecked(options.get(column_name, True))

    def export_json(self):
        return json.dumps(self.export_dict())

    def import_json(self, input_file):
        self.import_dict(json.loads(input_file))

    def changeEvent(self, e):
        super().changeEvent(e)
        cs = getattr(QEvent.Type, 'ColorSchemeChange', None)
        if e.type() in (QEvent.Type.ApplicationPaletteChange,
                        QEvent.Type.PaletteChange,
                        QEvent.Type.StyleChange,
                        QEvent.Type.ThemeChange) or (cs and e.type() == cs):
            self._view.setStyleSheet("")
            self._set_style_sheet()