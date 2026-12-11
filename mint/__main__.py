# Description: The MINT application to interact and explore data signals from codac databases and IMAS IDSs
# Author: Jaswant Sai Panchumarti

import faulthandler
import platform
import sys
from pathlib import Path
from mint.app import create_app, dirs, run_app
import os
from iplotLogging import setupLogger

logger = setupLogger.get_logger(__name__)

# The file a native crash writes to, open from the start: when MINT crashes, nothing can be opened any more.
_crash_file = None


def keep_native_crashes():
    """Have a native crash, which ends MINT with nothing in its log (a segmentation fault in Qt or in a data access
    library), write the Python stack of each thread to mint_crash_<computer>.log, in the folder of the logs."""
    global _crash_file
    folder = os.path.join(os.environ.get('IPLOT_LOG_PATH') or os.path.join(str(Path.home()), '.local', '1Dtool'),
                          'logs')
    try:
        os.makedirs(folder, exist_ok=True)
        _crash_file = open(os.path.join(folder, f"mint_crash_{platform.node()}.log"), 'a', encoding='utf-8')
    except OSError as e:
        logger.warning(f"A native crash won't be written to the folder of the logs: {e}")
        return
    faulthandler.enable(_crash_file, all_threads=True)


def load_env(fpath):
    with open(fpath, 'r') as f:
        line = f.readline()
        while line:
            keyval = line.split("=")
            if len(keyval) == 2:
                os.environ[keyval[0]] = keyval[1]
            line = f.readline()


def main():
    if os.environ.get('MINT_XK_CONFIG') is not None and os.path.isfile(os.environ.get('MINT_XK_CONFIG')):
        logger.info("Found an environment XK_CONFIG file for MINT")
        load_env(os.environ.get('MINT_XK_CONFIG'))
    keep_native_crashes()

    q_app, args = create_app(sys.argv)
    dirs.update(__file__)
    sys.exit(run_app(q_app, args))


if __name__ == "__main__":
    main()
