"""Help > About MINT lists MINT, its packages and those it runs with, each with the version that runs and where it is
imported from: the version of a package imported is that of its module, as the sources of a checkout give it."""

import json
import unittest
from importlib import metadata
from unittest import mock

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

    def test_a_package_that_is_not_there_has_no_version_nor_path(self):
        self.assertEqual((version_of('not-a-package'), path_of('not-a-package')), ('---', '---'))


if __name__ == '__main__':
    unittest.main()
