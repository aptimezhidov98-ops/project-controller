"""Regression coverage for the developer quality runner's process boundary."""

import io
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from test_ci_properties import PROTOCOL_IDS, example

from scripts import check_quality
from scripts.check_ci_properties import REQUIRED_PROPERTIES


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

    def _main(self, *args):
        with patch.object(sys, "argv", ["check_quality.py", *args]), patch.object(sys, "path", list(sys.path)):
            try:
                return check_quality.main()
            except SystemExit as error:
                return error.code

    def test_default_and_coverage_file_keep_existing_full_coverage_path(self):
        for args, paths in (((), []),
                            (("--coverage-file", "project_controller/local_checks.py"),
                             [str(check_quality._ROOT / "project_controller/local_checks.py")])):
            with (self.subTest(args=args),
                  patch.object(check_quality.importlib.util, "find_spec", return_value=object()),
                  patch.object(check_quality, "_statics", return_value=True) as statics,
                  patch.object(check_quality, "_focused", return_value=True) as focused,
                  patch.object(check_quality, "_with_coverage", return_value=True) as coverage,
                  patch.object(check_quality.subprocess, "run") as process):
                self.assertEqual(self._main(*args), 0)
                statics.assert_called_once_with()
                focused.assert_called_once_with([])
                coverage.assert_called_once_with(paths)
                process.assert_not_called()

    def test_invalid_parallel_coverage_options_stop_before_checks(self):
        cases = (
            (("--workers", "2"), "requires --no-coverage"),
            (("--workers", "2", "--coverage-file", "project_controller/local_checks.py"), "requires --no-coverage"),
            (("--no-coverage", "--coverage-file", "project_controller/local_checks.py"),
             "--coverage-file cannot be used with --no-coverage"),
            (("--workers", "3"), "invalid choice"),
        )
        for args, reason in cases:
            with (self.subTest(args=args), redirect_stderr(io.StringIO()) as output,
                  patch.object(check_quality, "_statics") as statics,
                  patch.object(check_quality, "_run_suites") as suites):
                self.assertEqual(self._main(*args), 2)
                self.assertIn(reason, output.getvalue())
                statics.assert_not_called()
                suites.assert_not_called()

    def test_explicit_no_coverage_runs_exact_one_strict_full_worker_command(self):
        for workers in (1, 2):
            with (self.subTest(workers=workers), redirect_stdout(io.StringIO()) as output,
                  patch.object(check_quality.importlib.util, "find_spec", return_value=object()),
                  patch.object(check_quality, "_statics", return_value=True) as statics,
                  patch.object(check_quality, "_suite") as direct,
                  patch.object(check_quality, "_with_coverage") as coverage,
                  patch.object(check_quality.subprocess, "run",
                               return_value=subprocess.CompletedProcess([], 0)) as run):
                self.assertEqual(self._main("--workers", str(workers), "--no-coverage"), 0)
                statics.assert_called_once_with()
                direct.assert_not_called()
                coverage.assert_not_called()
                run.assert_called_once_with(
                    [sys.executable, "-B", "-m", "scripts.parallel_tests", "--workers", str(workers), "--strict-local"],
                    cwd=check_quality._ROOT, check=False,
                )
                self.assertIn("coverage was not measured", output.getvalue())

    def test_parallel_full_still_runs_after_failed_checks_and_propagates_any_failure(self):
        for static_ok, focus_status, worker_status in ((False, 0, 0), (True, 1, 0), (True, 0, 7), (True, 0, -9)):
            with (self.subTest(static_ok=static_ok, focus=focus_status, worker=worker_status),
                  redirect_stdout(io.StringIO()),
                  patch.object(check_quality.importlib.util, "find_spec", return_value=object()),
                  patch.object(check_quality, "_statics", return_value=static_ok),
                  patch.object(check_quality, "_with_coverage") as coverage,
                  patch.object(check_quality.subprocess, "run", side_effect=[
                      subprocess.CompletedProcess([], focus_status), subprocess.CompletedProcess([], worker_status),
                  ]) as run):
                self.assertEqual(self._main("--test", "test_fixture.py", "--workers", "2", "--no-coverage"), 1)
                self.assertEqual(run.call_count, 2)
                self.assertEqual(run.call_args_list[0].args[0][-1], "test_fixture.py")
                self.assertEqual(run.call_args_list[1].args[0],
                                 [sys.executable, "-B", "-m", "scripts.parallel_tests", "--workers", "2", "--strict-local"])
                coverage.assert_not_called()

    def test_serial_full_gate_requires_new_cases_but_focused_suite_is_not_full(self):
        all_cases = REQUIRED_PROPERTIES | PROTOCOL_IDS
        for pattern, ids, expected in (("test*.py", all_cases, True), ("test*.py", REQUIRED_PROPERTIES, False),
                                       ("test_fixture.py", {"ordinary"}, True)):
            with (redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()),
                  patch.object(unittest.TestLoader, "discover", return_value=unittest.TestSuite(
                      example(name) for name in ids))):
                self.assertEqual(check_quality._suite(pattern), expected)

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
