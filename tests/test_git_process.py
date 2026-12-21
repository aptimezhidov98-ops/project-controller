"""The bounded local Git transport reaps a real child on each refusal."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from time import monotonic
from unittest.mock import patch

from project_controller.git_change_inventory import InventoryError, _run_git


class GitProcessTests(unittest.TestCase):
    def assert_aborted(self, directory, expected, script, bound):
        create = subprocess.Popen
        children = []

        def spawn(command, **options):
            self.assertEqual(command[-3:], ["cat-file", "blob", "a" * 40])
            child = create([sys.executable, "-B", "-c", script], **options)
            children.append(child)
            return child

        with (
            patch("project_controller.git_change_inventory.subprocess.Popen", side_effect=spawn),
            self.assertRaisesRegex(InventoryError, expected) as caught,
        ):
            _run_git(sys.executable, directory, ("cat-file", "blob", "a" * 40), 16, monotonic() + bound)
        self.assertNotIn("fixture-only detail", str(caught.exception))
        child, = children
        self.assertIsNotNone(child.poll())

    def test_timeout_output_limit_and_failed_child_do_not_return_partial_output(self):
        cases = (
            ("deadline", "import time; time.sleep(20)", 0.25),
            ("exceeds", "import time; print('x' * 128, flush=True); time.sleep(20)", 5),
            ("pinned objects", "import sys; sys.stderr.write('fixture-only detail'); sys.exit(7)", 5),
        )
        with tempfile.TemporaryDirectory() as directory:
            for expected, script, bound in cases:
                with self.subTest(expected=expected):
                    self.assert_aborted(Path(directory), expected, script, bound)
