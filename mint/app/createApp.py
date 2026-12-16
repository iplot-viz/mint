# Description: The MINT application attributes and arguments can be configured here.
# Author: Jaswant Sai Panchumarti

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication

import os
from argparse import ArgumentParser, Namespace
from iplotlib.core.display import apply_hidpi_policy
from iplotLogging import setupLogger
# Computed once at import: from a checkout, every get_versions() call runs git.
from mint import __version__

logger = setupLogger.get_logger(__name__)


CANVAS_IMPLS = ('matplotlib', 'pyqt')
#: The organization and application names of the QApplication, which its settings are kept under.
ORGANIZATION = "ITER"
APPLICATION = "MINT"

DEFAULT_DATA_ACCESS_WORKERS = 2
MAX_DATA_ACCESS_WORKERS = 8


def default_canvas_impl() -> str:
    """Canvas implementation used without --impl: MINT_IMPL when it names one, matplotlib otherwise."""
    value = os.environ.get('MINT_IMPL', '').strip().lower()
    return value if value in CANVAS_IMPLS else 'matplotlib'


def data_access_workers() -> int:
    """Threads reading data in the background: MINT_DATA_ACCESS_WORKERS, kept between 0 and 8, or 2 when it is
    not a number.

    0 reads the data in the GUI thread, without worker threads.
    """
    value = os.environ.get('MINT_DATA_ACCESS_WORKERS')
    if value is None:
        return DEFAULT_DATA_ACCESS_WORKERS
    try:
        workers = int(value)
    except ValueError:
        logger.warning(f"MINT_DATA_ACCESS_WORKERS={value!r} is not a number, "
                       f"{DEFAULT_DATA_ACCESS_WORKERS} is used instead")
        return DEFAULT_DATA_ACCESS_WORKERS
    if not 0 <= workers <= MAX_DATA_ACCESS_WORKERS:
        workers = min(max(workers, 0), MAX_DATA_ACCESS_WORKERS)
        logger.warning(f"MINT_DATA_ACCESS_WORKERS={value!r} is out of 0-{MAX_DATA_ACCESS_WORKERS}, "
                       f"{workers} is used instead")
    return workers


def create_app(argv=None) -> (QApplication, Namespace):
    if argv is None:
        argv = []
    parser = ArgumentParser(description='MINT application')
    parser.add_argument('--impl', metavar='canvas_impl',
                        help='Use canvas implementation (matplotlib/pyqt); MINT_IMPL sets the default',
                        choices=list(CANVAS_IMPLS), default=default_canvas_impl())
    parser.add_argument('--use-fallback-samples', dest='use_fallback_samples', action='store_true', default=False)
    parser.add_argument('-b', dest='blueprint_file', metavar='blueprint_file',
                        help='Load blueprint from .json file', default=None)
    parser.add_argument('-d', dest='scsv_file', metavar='scsv_file',
                        help='Load variables table from file')
    parser.add_argument('--ld', dest='last_dump', action='store_true', default=False,
                        help='Load variables table from last dump file')
    parser.add_argument('-w', dest='json_file', metavar='json_file',
                        help='Load a workspace from json file')
    parser.add_argument('-e', dest='image_file', metavar='image_file',
                        help='Load canvas from JSON and save to file (PNG/SVG/PDF...)')
    parser.add_argument('--ew', dest='export_width', metavar='export_width',
                        type=int, default=1920, help='Exported image width')
    parser.add_argument('--eh', dest='export_height', metavar='export_height',
                        type=int, default=1080, help='Exported image height')
    parser.add_argument('--ed', dest='export_dpi', metavar='export_dpi',
                        type=int, default=100, help='Exported image DPI')
    parser.add_argument('--ea', '--export-autoscale', dest='export_autoscale', action='store_true', default=False,
                        help='Force an "Autoscale All" on the Y axes of the exported image '
                             '(instead of keeping the Y limits saved in the workspace). '
                             'Only used together with -e; has no effect otherwise.')
    parser.add_argument('--ui-scale', dest='ui_scale', metavar='ui_scale', default=None,
                        help='UI scale: auto, off, or a factor such as 1.5. Overrides the '
                             'persisted Appearance setting for this run; IPLOT_UI_SCALE '
                             'overrides both.')
    parser.add_argument('--display-info', dest='display_info', action='store_true', default=False,
                        help='Print the detected screen metrics and the resolved UI scale, '
                             'then exit. Use this when reporting a rendering problem.')
    parser.add_argument('--version', action='version',
                        version=f"{parser.prog} - {__version__}")
    args = parser.parse_args()

    # Both of these are read once, when the QApplication is constructed, so
    # they have to be set here rather than in entryPoint. A --ui-scale applies to this run only and is not persisted.
    apply_hidpi_policy()
    from mint.gui.mtAppearance import restore_appearance, start_ui_scale
    start_ui_scale(args.ui_scale, application_settings())

    qApp = QApplication(argv)
    qApp.setApplicationName(APPLICATION)
    qApp.setApplicationVersion(__version__)
    qApp.setOrganizationDomain("www.iter.org")
    qApp.setOrganizationName(ORGANIZATION)

    # must come after the organization/application names are set: QSettings depends on them
    restore_appearance()
    return qApp, args


def application_settings() -> QSettings:
    """The settings QSettings() gives once the QApplication is built, before it is: those of the same format, which
    is not IniFormat on Windows (the registry) nor on Linux (MINT.conf)."""
    return QSettings(QSettings.defaultFormat(), QSettings.Scope.UserScope, ORGANIZATION, APPLICATION)
