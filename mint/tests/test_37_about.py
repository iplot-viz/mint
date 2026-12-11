"""Help > About MINT lists MINT, its packages and those it runs with, then the modules loaded with Load new module, each
with the version that runs and where it is imported from: the version of a package imported is that of its module, as
the sources of a checkout give it. Its link and its authors are those of the project on GitHub."""

import json
import sys
import types
import unittest
from importlib import metadata
from unittest import mock

from PySide6.QtWidgets import QLabel

from iplotProcessing.tools import Parser

import iplotDataAccess
import iplotlib
import iplotLogging
import iplotProcessing
import iplotWidgets

import mint
from mint.gui.mtAbout import OWN_PACKAGES, MTAbout, packages, path_of, version_of
from mint.tests.qAppSingleton import ensure_qapp


class AboutTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.app = ensure_qapp()

    def _listed(self) -> dict:
        about = MTAbout()
        self.addCleanup(about.deleteLater)
        about.catalog_environment()
        return json.loads(about.get_contents_as_string())

    def test_mint_and_its_packages_are_listed_with_the_version_that_runs(self):
        listed = self._listed()

        for module in (mint, iplotDataAccess, iplotlib, iplotLogging, iplotProcessing, iplotWidgets):
            with self.subTest(module.__name__):
                self.assertEqual(listed[module.__name__], {'Version': module.__version__, 'Path': module.__file__})

    def test_the_packages_the_installation_of_mint_needs_are_listed_too(self):
        required = ['iplotWidgets>=1.6.0', 'newpackage>=1.0', 'llama-cpp-python==0.3.36; extra == "assistant"',
                    'pytest>=6.0; extra == "test"']
        with mock.patch.object(metadata, 'requires', return_value=required):
            listed = packages()

        self.assertIn('newpackage', listed)
        self.assertNotIn('pytest', listed)
        self.assertEqual((listed.count('iplotWidgets'), listed.count('llama-cpp-python')), (1, 1))

    def test_without_the_installation_of_mint_its_packages_are_listed(self):
        # As when MINT runs from its sources.
        with mock.patch.object(metadata, 'requires', side_effect=metadata.PackageNotFoundError('iter-mint')):
            listed = packages()

        self.assertEqual(listed[:len(OWN_PACKAGES)], OWN_PACKAGES)
        self.assertIn('iplotWidgets', OWN_PACKAGES)

    def test_the_modules_loaded_with_load_new_module_are_listed_with_their_version_and_path(self):
        module = types.ModuleType('mytools')
        module.__version__, module.__file__ = '0.3', '/somewhere/mytools.py'
        with mock.patch.dict(sys.modules, {'mytools': module}), \
                mock.patch.object(Parser, 'get_modules_names', return_value=['numpy', 'mytools', 'theirs.*']), \
                mock.patch.object(Parser, 'get_total_default_modules', return_value=1):
            listed = self._listed()

        self.assertEqual(listed['mytools (Load new module)'], {'Version': '0.3', 'Path': '/somewhere/mytools.py'})
        self.assertEqual(listed['theirs.* (Load new module)'], {'Version': '---', 'Path': '---'})
        self.assertNotIn('numpy (Load new module)', listed)

    def test_a_package_that_is_not_there_has_no_version_nor_path(self):
        self.assertEqual((version_of('not-a-package'), path_of('not-a-package')), ('---', '---'))

    def test_bugs_and_features_are_reported_on_github_and_the_authors_are_the_organization(self):
        about = MTAbout()
        self.addCleanup(about.deleteLater)
        texts = [label.text() for label in about.findChildren(QLabel)]

        self.assertTrue(any('href="https://github.com/iplot-viz/mint/issues/new"' in text for text in texts))
        self.assertFalse(any('jira' in text for text in texts))
        self.assertIn("Authors: ITER Organization", texts)


if __name__ == '__main__':
    unittest.main()
