# Description: A widget that shows a short description of MINT and 
#               all mint components/environment variables along with their versions where applicable.
# Author: Jaswant Sai Panchumarti
import importlib
import importlib.util
from importlib import metadata
import json
import re
import sys
import typing

from PySide6.QtCore import QCoreApplication, QEvent, Qt, QTimer
from PySide6.QtGui import QPalette, QShowEvent, QStandardItem, QStandardItemModel
from PySide6.QtWidgets import QAbstractItemView, QGridLayout, QLabel, QPushButton, QTableView, QDialog, QVBoxLayout, \
    QWidget, QMainWindow

from iplotProcessing.tools import Parser
from iplotWidgets.sizing import clamp_to_screen
from mint.tools.icon_loader import create_pxmap

#: MINT and its packages.
OWN_PACKAGES = ['mint', 'iplotDataAccess', 'iplotlib', 'iplotLogging', 'iplotProcessing', 'iplotWidgets']
#: Those and the packages MINT runs with. Those its installation needs besides are added (see packages).
PACKAGES = OWN_PACKAGES + ['cachetools', 'cryptography', 'llama-cpp-python', 'matplotlib', 'numpy', 'openpyxl',
                           'pandas', 'psutil', 'pypdf', 'pyqtgraph', 'PySide6', 'requests', 'scipy', 'sseclient-py']
#: The name MINT is installed with, and the names of the packages imported under another one.
DISTRIBUTIONS = {'mint': 'iter-mint'}
IMPORTED_AS = {'sseclient-py': 'sseclient', 'llama-cpp-python': 'llama_cpp'}
#: The extra of the installation the assistant runs with: those of the tests and of the documentation are not listed.
LISTED_EXTRAS = ('assistant',)


def packages() -> typing.List[str]:
    """PACKAGES, and the other packages the installation of MINT needs, if it is installed."""
    try:
        required = metadata.requires(DISTRIBUTIONS['mint']) or []
    except metadata.PackageNotFoundError:
        required = []
    names = list(PACKAGES)
    for requirement in required:
        extra = re.search(r"""extra\s*==\s*["']([^"']+)""", requirement)
        name = re.match(r"[A-Za-z0-9][A-Za-z0-9._-]*", requirement).group(0)
        if (extra is None or extra.group(1) in LISTED_EXTRAS) and name.lower() not in map(str.lower, names):
            names.append(name)
    return names


def version_of(package: str) -> str:
    """The version of the package that runs: that of its module, as the sources of a checkout give it, or that
    installed; '---' without either."""
    name = _imported_as(package)
    module = sys.modules.get(name)
    if module is None and package in OWN_PACKAGES:
        # One of MINT's own: imported to read it, it may run from sources other than those installed.
        try:
            module = importlib.import_module(name)
        except Exception:
            module = None
    version = getattr(module, '__version__', None)
    if version:
        return str(version)
    try:
        return metadata.version(DISTRIBUTIONS.get(package, package))
    except metadata.PackageNotFoundError:
        return '---'


def path_of(package: str) -> str:
    """Where the package is imported from, or '---'."""
    name = _imported_as(package)
    path = getattr(sys.modules.get(name), '__file__', None)
    if path:
        return path
    try:
        spec = importlib.util.find_spec(name)
    except (ImportError, ValueError):
        spec = None
    if spec is None:
        return '---'
    return spec.origin if spec.has_location else str(list(spec.submodule_search_locations or []))


def _imported_as(package: str) -> str:
    return IMPORTED_AS.get(package, package.replace('-', '_'))


def loaded_modules() -> typing.List[str]:
    """The modules loaded with Load new module, as expressions name them."""
    parser = Parser()
    return parser.get_modules_names()[parser.get_total_default_modules():]


bug_link = ("https://jira.iter.org/secure/CreateIssueDetails!init.jspa?pid=17100&issuetype=1"
            "&assignee=martinp6&summary=<Type your bug summary>")
feature_req_link = ("https://jira.iter.org/secure/CreateIssueDetails!init.jspa?pid=17100&issuetype=2"
                    "&assignee=martinp6&summary=<Type your feature request summary>")


class MTAbout(QDialog):
    def __init__(self, parent: typing.Optional[QMainWindow] = None):
        super().__init__(parent=parent)
        # The colour the links were drawn in.
        self._link_color = None
        self._model = QStandardItemModel()
        self._layout = QGridLayout()

        self._prepare_icon()
        self._layout.addWidget(self.iconLabel, 0, 0)
        self._prepare_description()
        self._layout.addWidget(self._descriptionWidget, 0, 1)
        self._prepare_environment_widget()
        self._layout.addWidget(self._environmentWidget, 1, 1)
        self._prepare_buttons()
        self._layout.addWidget(self._copyBtn, 2, 1)

        self.setLayout(self._layout)
        self.setWindowTitle("About MINT")
        clamp_to_screen(self, 1100, 420)

    def _prepare_buttons(self):
        self._copyBtn = QPushButton("Copy to clipboard", self)
        self._copyBtn.clicked.connect(
            lambda: QCoreApplication.instance().clipboard().setText(self.get_contents_as_string())
        )

    def _prepare_environment_widget(self):
        self._environmentWidget = QTableView(self)
        self._environmentWidget.setModel(self._model)
        self._environmentWidget.verticalHeader().hide()
        self._environmentWidget.setShowGrid(False)
        self._environmentWidget.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self._environmentWidget.setAlternatingRowColors(True)

    def _prepare_description(self):
        self._descriptionWidget = QWidget(self)
        self._descriptionWidget.setLayout(QVBoxLayout())
        heading = QLabel("About MINT")
        heading.setStyleSheet("font-weight: bold;")
        description = QLabel()
        description.setText("A Python Qt application for ITER Data Visualtization using the iplotlib framework.")
        jira = QLabel()
        jira.setOpenExternalLinks(True)
        self._links = jira
        self._set_links()
        jira.setTextInteractionFlags(Qt.LinksAccessibleByMouse)
        authors = QLabel()
        authors.setText("Authors: Jaswant Panchumarti, Lana Abadie, Piotr Mazur")
        self._descriptionWidget.layout().addWidget(heading)
        self._descriptionWidget.layout().addWidget(description)
        self._descriptionWidget.layout().addWidget(jira)
        self._descriptionWidget.layout().addWidget(authors)

    def _set_links(self):
        # Set empty first: the links take the colour of the palette when the text is set, and the same text is not.
        self._link_color = self._links.palette().color(QPalette.ColorRole.Link)
        self._links.setText('')
        self._links.setText(
            f"Report a <a href=\"{bug_link}\"> bug</a> or request a <a href=\"{feature_req_link}\"> feature</a>")

    def changeEvent(self, ev):
        super().changeEvent(ev)
        if ev.type() == QEvent.Type.PaletteChange and self.palette().color(QPalette.ColorRole.Link) != self._link_color:
            # Once the label has the new palette too.
            QTimer.singleShot(0, self._set_links)

    def _prepare_icon(self):
        self.iconLabel = QLabel("")
        self.iconLabel.setPixmap(create_pxmap('mint64x64'))

    def showEvent(self, ev: QShowEvent):
        self.catalog_environment()
        self._environmentWidget.resizeColumnsToContents()
        self._environmentWidget.resizeRowsToContents()
        return super().showEvent(ev)

    def catalog_environment(self):
        self._model.setColumnCount(3)
        self._model.setHeaderData(0, Qt.Horizontal, 'Package', Qt.DisplayRole)
        self._model.setHeaderData(1, Qt.Horizontal, 'Version', Qt.DisplayRole)
        self._model.setHeaderData(2, Qt.Horizontal, 'Path', Qt.DisplayRole)

        rows = [(package, version_of(package), path_of(package)) for package in packages()]
        for name in loaded_modules():
            module = name[:-2] if name.endswith('.*') else name
            rows.append((f"{name} (Load new module)", version_of(module), path_of(module)))
        self._model.setRowCount(0)
        for row, texts in enumerate(rows):
            for col, text in enumerate(texts):
                self._model.setItem(row, col, QStandardItem(text))

    def get_contents_as_string(self) -> str:
        """The table as JSON: the version and the path of each package, by its name."""
        columns = [self._model.headerData(col, Qt.Horizontal, Qt.DisplayRole)
                   for col in range(self._model.columnCount())]
        output = {}
        for row in range(self._model.rowCount()):
            texts = [self._model.item(row, col).text() for col in range(self._model.columnCount())]
            output[texts[0]] = dict(zip(columns[1:], texts[1:]))
        return json.dumps(output, indent=4)
