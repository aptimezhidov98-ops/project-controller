"""Handle lifetimes with a synthetic Windows API; no actual Codex process."""

import os
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from project_controller.windows_probe_pin import lock_executable_path


class PinTests(unittest.TestCase):
    def test_components_are_held_through_caller_and_closed_after(self):
        path = Path.cwd() / "tool" / "codex.exe"
        active = []

        @contextmanager
        def fake_open(target, *, directory):
            active.append((target, directory))
            try:
                yield
            finally:
                active.pop()

        with patch("project_controller.windows_probe_pin._open_component", fake_open):
            with lock_executable_path(path):
                self.assertEqual(active[-1], (path, False))
                self.assertEqual(active[-2], (path.parent, True))
                self.assertTrue(all(is_directory for _, is_directory in active[:-1]))
            self.assertEqual(active, [])

    def test_refused_component_releases_previous_handles(self):
        path = Path.cwd() / "tool" / "codex.exe"
        active = []

        @contextmanager
        def fake_open(target, *, directory):
            if not directory:
                raise PermissionError
            active.append(target)
            try:
                yield
            finally:
                active.pop()

        with (
            patch("project_controller.windows_probe_pin._open_component", fake_open),
            self.assertRaises(PermissionError),
            lock_executable_path(path),
        ):
            self.fail("An unpinned executable reached the caller.")
        self.assertEqual(active, [])

    def test_relative_path_never_opens_a_handle(self):
        with (
            patch("project_controller.windows_probe_pin._open_component") as opened,
            self.assertRaises(OSError),
            lock_executable_path(Path("relative") / "codex.exe"),
        ):
            self.fail("Relative executables are forbidden.")
        opened.assert_not_called()

    def test_native_pin_denies_replace_or_write_until_release(self):
        if os.name != "nt":
            return
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as name:
            path = Path(name).resolve() / "fake.exe"
            path.write_bytes(b"synthetic executable")
            with lock_executable_path(path):
                self.assertEqual(path.read_bytes(), b"synthetic executable")
                with self.assertRaises(PermissionError):
                    path.write_bytes(b"updated")
                with self.assertRaises(PermissionError):
                    path.rename(path.with_suffix(".moved"))
            path.write_bytes(b"updated")
            self.assertEqual(path.read_bytes(), b"updated")
