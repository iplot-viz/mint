# MINT

MINT (*Make Informative and Nice Trends*) is the ITER visualization tool for 1-D signals: a Qt
application that plots and compares CODAC plant data and IMAS data, from the archive or live.

How to use it is described in the [user manual](mint/data/help/manual.md). This file covers
installation, start-up options and development.

## Features

- Data sources: CODAC UDA, IMAS, CSV files, and MAST / MAST-U through `pyuda`.
- Time by absolute range, by pulse (several pulses can be overlaid), or relative to now with an
  optional refresh.
- A table of signals that also lays out the plots (row, column, stack, row and column spans), with a
  variable browser for each data source. The table can be saved as a signal set (`.scsv`).
- *Draw* reads the archive in the background; *Stream* follows live data.
- Plots drawn with matplotlib (default) or PyQtGraph.
- Canvas tools: move and resize plots, grid layout, crosshair, pan, zoom, distance, rulers,
  statistics, mini-map, undo and redo.
- Expressions on signals with NumPy and your own Python modules.
- Preferences for the canvas, each plot, signal and axis; light or dark theme.
- Workspaces (JSON) that save the table, the time settings and the plots. Export of the data to
  Parquet or HDF5, of the drawn points to CSV, and of the canvas to an image.
- An optional assistant, which runs on the local computer without network, that turns requests in
  plain English into changes to the table and the plots.

## Requirements

- Python >= 3.9 (CI runs on Python 3.11, on Linux and Windows)
- The other dependencies, including PySide6, matplotlib and PyQtGraph (through iplotlib), are
  installed by pip. The direct ones are listed in [pyproject.toml](pyproject.toml).
- Each data source type needs its client library: the UDA client module `uda_client_reader` for
  `CODAC_UDA`, the `imas` or `pyuda` extra of iplotDataAccess for `IMAS` or `PYUDA`
  (`pip install "iplotDataAccess[imas]"`). `CSV` needs nothing more.

## Installation

From PyPI:

```bash
pip install iter-mint
```

Optional extras:

| Extra       | Installs                                                  |
|-------------|-----------------------------------------------------------|
| `assistant` | `llama-cpp-python`, the runtime of the assistant          |
| `test`      | `pytest`, `pytest-cov`, `matplotlib`, `markdown`          |
| `docs`      | `markdown`, to build the user manual                      |

The assistant runtime installs ready built from its CPU wheel index; without it pip has to
compile it:

```bash
pip install "iter-mint[assistant]" --extra-index-url https://abetlen.github.io/llama-cpp-python/whl/cpu
```

The assistant is off unless `MINT_ASSISTANT=1` and `MINT_ASSISTANT_MODEL`, the path of the model
file (`.gguf`), are set: see section 2.11 of the user manual.

From source, with test dependencies:

```bash
git clone https://github.com/iplot-viz/mint.git
cd mint
pip install -e ".[test]"
```

The `develop` branch may need the `develop` branches of the iplot packages that are not on PyPI yet;
the CI installs them first (see [.github/workflows/test.yml](.github/workflows/test.yml)).

On ITER's CODAC terminals and SDCC cluster, see section 2.1 of the user manual.

## Run the app

```bash
mint
```

Main options (`mint --help` lists them all):

| Option                     | Meaning                                                                                  |
|----------------------------|------------------------------------------------------------------------------------------|
| `--impl {matplotlib,pyqt}` | Plotting library. Default: `MINT_IMPL`, or `matplotlib`.                                 |
| `-w FILE`                  | Open a workspace (`.json`).                                                              |
| `-d FILE`                  | Load a signal set (`.scsv`) into the table.                                              |
| `--ld`                     | Load the table from the last dump (a copy saved at each *Draw*).                         |
| `-e IMAGE`                 | With `-w`: draw the workspace, save it to an image file and exit, without showing the window. |
| `--ew`, `--eh`, `--ed`     | Width, height and DPI of that image (default 1920, 1080, 100).                           |
| `--ea`                     | With `-e`: autoscale the Y axes instead of keeping the limits saved in the workspace.    |
| `--ui-scale SCALE`         | `auto`, `off` or a factor such as `1.5`, for this run only.                              |
| `--display-info`           | Print the screen metrics and the UI scale, then exit.                                    |
| `--version`                | Print the version and exit.                                                              |

## Configuration

MINT reads its data sources from a JSON file: the one named by `IPLOT_SOURCES_CONFIG`, or else
`mydatasources.cfg` in the folder MINT is started from. If it finds no data source it can use, MINT
exits with *no data sources found, exiting*. [mint/mydatasources.cfg](mint/mydatasources.cfg) is an
example, with the ITER servers; the keys are described in section 2.10 of the user manual.

Main environment variables:

| Variable               | Meaning                                                                                    |
|------------------------|--------------------------------------------------------------------------------------------|
| `IPLOT_SOURCES_CONFIG` | Data sources file (see above).                                                             |
| `MINT_IMPL`            | Default plotting library: `matplotlib` or `pyqt`.                                          |
| `IPLOT_LOG_PATH`       | Base folder of the logs, written to `<IPLOT_LOG_PATH>/logs/`. Default: `~/.local/1Dtool`.  |
| `IPLOT_LOG_LEVEL`      | `DEBUG`, `INFO` (default), `WARNING`, `ERROR` or `CRITICAL`.                               |
| `IPLOT_CANVAS_CONFIG`  | Preferences file shared among users. Takes precedence over the preferences saved in `~/.local/1DPreferences/default_properties.json`. |

Others (background reading, streaming, assistant) are described in the user manual.

## User manual

The user manual is [mint/data/help/manual.md](mint/data/help/manual.md). In MINT it opens from
*Help > User Manual*; *Help > Context Help* (F1) opens it at the section of the focused area, and
*Help > Error Reference* at the error catalogue. It can be read on GitHub, but its figures and the
parts generated from the code show only in the app.

The embedded manual (`mint/data/help/manual.html`) is generated from `manual.md` plus sections
injected from the code (keyboard shortcuts, access modes, supported data source types); the error
catalogue is added from `mint/data/help/errors.json` when the manual is opened. A GitHub Action
regenerates the HTML when a push changes the manual or the code it is built from, and the CI checks
that it is up to date: you only edit the Markdown.

To preview a change locally before pushing:

```bash
pip install -e ".[docs]"
python -m mint.tools.build_manual          # writes manual.html
python -m mint.tools.build_manual --check  # exits with 1 if manual.html is out of date
```

## Related packages

- [iplotlib](https://github.com/iplot-viz/iplotlib): the plotting library, with its matplotlib and
  PyQtGraph backends.
- [iplotDataAccess](https://github.com/iplot-viz/iplotdataaccess): reads the data sources.
- [iplotWidgets](https://github.com/iplot-viz/iplotwidgets): Qt widgets such as the variable and
  pulse browsers.
- [iplotProcessing](https://github.com/iplot-viz/iplotprocessing): signal expressions.
- [iplotLogging](https://github.com/iplot-viz/iplotlogging): logging.

## Running the tests

See [TESTING.md](TESTING.md): how to run them, what each test covers and how the image baselines
work.

## Contributing

1. Fork the repository.
2. Create your feature branch: `git checkout -b my-new-feature`
3. Commit your changes: `git commit -am 'Add some feature'`
4. Push to the branch: `git push origin my-new-feature`
5. Open a pull request against `develop`.

## License

MIT
