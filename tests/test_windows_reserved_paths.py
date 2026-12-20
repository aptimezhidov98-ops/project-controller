"""Preserve local path protection on Python versions without pathlib.is_reserved."""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from project_controller.local_file import LocalFileError, validate_local_path


class WindowsReservedPathTests(unittest.TestCase):
    def test_windows_uses_modern_checker_without_the_removed_method(self):
        module = "project_controller.local_file"
        path = r"C:\local\data.json"
        with (patch(f"{module}.os", SimpleNamespace(name="nt")),
              patch("ntpath.isreserved", side_effect=[False, True], create=True) as reserved,
              patch(f"{module}.PureWindowsPath", side_effect=AttributeError("method removed in 3.15"))):
            validate_local_path(path)
            with self.assertRaises(LocalFileError):
                validate_local_path(r"C:\local\NUL")
        self.assertEqual(reserved.call_count, 2)

    def test_legacy_windows_still_denies_device_names(self):
        module = "project_controller.local_file"
        with (patch(f"{module}.os", SimpleNamespace(name="nt")),
              patch("ntpath.isreserved", None, create=True),
              patch(f"{module}.PureWindowsPath", side_effect=lambda path: SimpleNamespace(
                  is_reserved=lambda: path.endswith("NUL")))):
            validate_local_path(r"C:\local\data.json")
            with self.assertRaises(LocalFileError):
                validate_local_path(r"C:\local\NUL")
