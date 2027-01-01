"""Safety checks for the optional parallel unittest runner."""

import io
import sys
import unittest
from concurrent.futures import Future
from concurrent.futures.process import BrokenProcessPool
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

from scripts import parallel_tests as runner


def example(name, outcome="ok"):
    class Case(unittest.TestCase):
        def id(self):
            return name

        def runTest(self):
            if outcome == "skip":
                self.skipTest("reason")
            if outcome == "fail":
                self.fail("broken case")
            if outcome == "subtest":
                with self.subTest(row=1):
                    self.fail("broken row")

    return Case()


class ParallelTests(unittest.TestCase):
    def test_empty_and_duplicate_plans_are_rejected(self):
        for groups in [[], [unittest.TestSuite()], [example("a"), example("a")]]:
            with self.subTest(groups=groups), self.assertRaises(ValueError):
                runner.plan(groups)

    def test_suite_stays_together_and_reports_actual_ids(self):
        group = unittest.TestSuite([example("a"), example("b", "skip")])
        self.assertEqual(runner.plan([group]), [("a", "b")])
        result = runner.run_group(group)
        self.assertEqual(result.started, ("a", "b"))
        self.assertEqual(result.passed, ("a",))
        self.assertEqual(result.skipped, (("b", "reason"),))
        self.assertTrue(result.matches(("a", "b")))
        self.assertFalse(result.matches(("b", "a")))
        self.assertFalse(result.matches(("a",)))

    def test_failure_subtest_and_skipped_module_cannot_hide_missing_cases(self):
        for kind in ("fail", "subtest"):
            with self.subTest(kind=kind):
                result = runner.run_group(unittest.TestSuite([example("a", kind)]))
                self.assertFalse(result.matches(("a",)))
                self.assertIn("FAIL", result.log)

        class Broken(unittest.TestCase):
            @classmethod
            def setUpClass(cls):
                raise unittest.SkipTest("fixture unavailable")

            def runTest(self):
                pass

        case = Broken()
        self.assertFalse(runner.run_group(unittest.TestSuite([case])).matches((case.id(),)))

    def test_incomplete_or_duplicate_terminal_events_fail(self):
        result = runner.run_group(unittest.TestSuite([example("a"), example("b")]))
        for outcomes in [("a",), ("a", "a"), ("a", "b", "b")]:
            with self.subTest(outcomes=outcomes), patch.object(result, "passed", outcomes):
                self.assertFalse(result.matches(("a", "b")))

    def test_outcome_reported_during_another_test_is_rejected(self):
        class Misreported(unittest.TestSuite):
            def run(self, result, debug=False):
                first, second = self
                result.startTest(first)
                result.addSuccess(first)
                if self.skip_second:
                    result.addSkip(second, "reason")
                else:
                    result.addSuccess(second)
                result.stopTest(first)
                result.startTest(second)
                result.stopTest(second)
                return result

        for skip in (False, True):
            with self.subTest(skip=skip):
                group = Misreported([example("a"), example("b")])
                group.skip_second = skip
                expected, = runner.plan([group])
                self.assertFalse(runner.run_group(group).matches(expected))

    def test_matching_name_cannot_substitute_for_the_active_test(self):
        class Substitution(unittest.TestSuite):
            def run(self, result, debug=False):
                case, = self
                result.startTest(case)
                result.addSuccess(example(case.id()))
                result.stopTest(case)
                return result

        group = Substitution([example("a")])
        self.assertFalse(runner.run_group(group).matches(("a",)))

    def test_only_exact_platform_and_dependency_skips_are_allowed(self):
        self.assertEqual(runner.expected_skips(windows=False, properties=True), {})
        self.assertEqual(len(runner.expected_skips(windows=True, properties=True)), 1)
        self.assertEqual(len(runner.expected_skips(windows=True, properties=False)), 4)
        self.assertEqual(len(runner.expected_skips(windows=False, properties=False)), 3)
        self.assertFalse(runner.complete({"ordinary"}, {}, properties=True, windows=False))
        self.assertTrue(runner.complete(set(runner.CURRENT_REQUIRED_PROPERTIES), {}, properties=True, windows=False))
        allowed = runner.expected_skips(windows=False, properties=False)
        self.assertTrue(runner.complete({"ordinary"}, allowed, properties=False, windows=False))
        self.assertFalse(runner.complete({"ordinary"}, {**allowed, "new": "skip"}, properties=False, windows=False))
        self.assertFalse(runner.complete({"ordinary"}, dict.fromkeys(allowed, "other"),
                                         properties=False, windows=False))

    def test_strict_local_rejects_even_ci_allowed_skips_and_missing_properties(self):
        passed = set(runner.CURRENT_REQUIRED_PROPERTIES)
        self.assertTrue(runner.complete(passed, {}, properties=True, windows=False, strict_local=True))
        self.assertTrue(runner.complete(passed, {}, properties=True, windows=True, strict_local=True))
        for windows, properties in ((True, True), (False, False), (True, False)):
            allowed = runner.expected_skips(windows=windows, properties=properties)
            with self.subTest(windows=windows, properties=properties):
                self.assertTrue(allowed)
                self.assertTrue(runner.complete(passed, allowed, properties=properties, windows=windows))
                self.assertFalse(runner.complete(passed, allowed, properties=properties, windows=windows,
                                                 strict_local=True))
        self.assertFalse(runner.complete({"ordinary"}, {}, properties=True, windows=False, strict_local=True))
        self.assertFalse(runner.complete(passed, {}, properties=False, windows=False, strict_local=True))
        self.assertFalse(runner.complete(set(), {}, properties=True, windows=False, strict_local=True))

    def test_missing_generated_trace_or_unexpected_skip_cannot_pass_current_gate(self):
        from test_ci_properties import PROTOCOL_IDS

        expected = runner.CURRENT_REQUIRED_PROPERTIES
        self.assertTrue(PROTOCOL_IDS <= expected)
        for name in PROTOCOL_IDS:
            for strict in (True, False):
                self.assertFalse(runner.complete(set(expected - {name}), {}, properties=True, windows=False,
                                                 strict_local=strict))
                self.assertFalse(runner.complete(set(expected - {name}), {name: "unexpected"},
                                                 properties=True, windows=False, strict_local=strict))
        self.assertEqual(runner.expected_skips(windows=False, properties=False)[
            "unittest.loader.ModuleSkipped.test_protocol_traces_properties"],
            "install Hypothesis to run generated protocol traces")

    def test_strict_local_run_rejects_exact_windows_ci_skip(self):
        # A complete synthetic worker result can be accepted by the CI
        # policy, but the same result is incomplete in the local gate.
        passed = tuple(sorted(runner.CURRENT_REQUIRED_PROPERTIES))
        skipped = tuple(runner.expected_skips(windows=True, properties=True).items())
        expected = passed + tuple(name for name, _ in skipped)
        result = runner.BatchResult(expected, passed, skipped, True, 0.1, "")
        for strict in (False, True):
            with (self.subTest(strict=strict), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()),
                  patch.object(runner, "os", SimpleNamespace(name="nt")),
                  patch.object(runner.importlib.util, "find_spec", return_value=object()),
                  patch.object(runner, "discover", return_value=[unittest.TestSuite(example(n) for n in expected)]),
                  patch.object(runner, "ProcessPoolExecutor") as pool):
                completed = Future()
                completed.set_result(result)
                pool.return_value.__enter__.return_value.submit.return_value = completed
                self.assertEqual(runner.run(2, strict_local=strict), not strict)

    def test_strict_local_missing_hypothesis_stops_before_discovery_or_workers(self):
        with (redirect_stderr(io.StringIO()) as output,
              patch.object(runner.importlib.util, "find_spec", return_value=None),
              patch.object(runner, "discover") as discover, patch.object(runner, "ProcessPoolExecutor") as pool):
            self.assertFalse(runner.run(2, strict_local=True))
            self.assertIn("Hypothesis", output.getvalue())
            discover.assert_not_called()
            pool.assert_not_called()

    def test_strict_local_cli_is_opt_in_and_child_failure_still_propagates(self):
        for strict in (False, True):
            with (self.subTest(strict=strict),
                  patch.object(sys, "argv", ["parallel_tests", "--workers", "2"] + (["--strict-local"] if strict else [])),
                  patch.object(runner, "run", return_value=True) as run):
                try:
                    code = runner.main()
                except SystemExit as error:
                    code = error.code
                self.assertEqual(code, 0)
                run.assert_called_once_with(2, strict_local=strict)

        with (redirect_stdout(io.StringIO()), patch.object(runner.importlib.util, "find_spec", return_value=object()),
              patch.object(runner, "discover", return_value=[example("worker-case")]),
              patch.object(runner, "ProcessPoolExecutor") as pool):
            failed = Future()
            failed.set_exception(BrokenProcessPool("synthetic worker crash"))
            pool.return_value.__enter__.return_value.submit.return_value = failed
            with self.assertRaises(BrokenProcessPool):
                runner.run(2, strict_local=True)

    def test_incomplete_lifecycle_and_worker_disagreement(self):
        class Interrupted(unittest.TestCase):
            def run(self, result=None):
                result.startTest(self)
                result.addSuccess(self)
                return result

            def runTest(self):
                pass

        case = Interrupted()
        self.assertFalse(runner.run_group(unittest.TestSuite([case])).matches((case.id(),)))
        with (patch.object(runner, "worker_groups", return_value=[example("actual")]),
              self.assertRaises(ValueError)):
            runner.execute(0, ("expected",))
