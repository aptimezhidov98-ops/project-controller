"""Regression coverage for the developer quality runner's process boundary."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import check_quality


class QualityRunnerTests(unittest.TestCase):
    def _no_coverage(self):
        finder = patch.object(check_quality.importlib.util, "find_spec", return_value=None)
        finder.start()
        self.addCleanup(finder.stop)

    def test_focused_checks_are_isolated_and_never_replace_full_suite(self):
        self._no_coverage()
        patterns = ["test_history_freshness_properties.py", "nothing_matches_this.py"]
        with patch.object(check_quality, "_suite", return_value=True) as suite, patch.object(
            check_quality.subprocess, "run",
            side_effect=[subprocess.CompletedProcess([], 0), subprocess.CompletedProcess([], 1)],
        ) as process:
            self.assertFalse(check_quality._run_suites(patterns))
        suite.assert_called_once_with("test*.py")
        self.assertEqual([call.args[0][-1] for call in process.call_args_list], patterns)
        self.assertTrue(all(call.args[0][:2] == [sys.executable, "-B"]
                            for call in process.call_args_list))

    def test_full_only_runs_once_without_a_worker(self):
        self._no_coverage()
        with patch.object(check_quality, "_suite", return_value=True) as suite, patch.object(
            check_quality.subprocess, "run"
        ) as process:
            self.assertTrue(check_quality._run_suites([]))
        suite.assert_called_once_with("test*.py")
        process.assert_not_called()

    def test_subprocess_rejects_success_text_with_skipped_test(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tests = root / "tests"
            tests.mkdir()
            (tests / "test_fixture.py").write_text(
                "import unittest\n"
                "class Fixture(unittest.TestCase):\n"
                "    def test_runs(self): pass\n"
                "    @unittest.skip('not measured')\n"
                "    def test_not_measured(self): pass\n",
                encoding="utf-8",
            )
            worker = ("import sys; from pathlib import Path; from scripts import check_quality; "
                      "check_quality._ROOT = Path(sys.argv[1]); "
                      "sys.exit(not check_quality._suite('test_fixture.py'))")
            run = subprocess.run([sys.executable, "-B", "-c", worker, str(root)],
                                 cwd=check_quality._ROOT, capture_output=True, timeout=15, check=False)
        self.assertEqual(run.returncode, 1)
        self.assertIn(b"OK (skipped=1)", run.stderr)
        self.assertIn(b"INCOMPLETE: 2 tests run, 1 skipped.", run.stderr)
