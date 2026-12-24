"""Safety checks for the optional parallel unittest runner."""

import unittest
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

    def test_only_exact_platform_and_dependency_skips_are_allowed(self):
        self.assertEqual(runner.expected_skips(windows=False, properties=True), {})
        self.assertEqual(len(runner.expected_skips(windows=True, properties=True)), 1)
        self.assertEqual(len(runner.expected_skips(windows=True, properties=False)), 3)
        self.assertEqual(len(runner.expected_skips(windows=False, properties=False)), 2)
        self.assertFalse(runner.complete({"ordinary"}, {}, properties=True, windows=False))
        self.assertTrue(runner.complete(set(runner.REQUIRED_PROPERTIES), {}, properties=True, windows=False))
        allowed = runner.expected_skips(windows=False, properties=False)
        self.assertTrue(runner.complete({"ordinary"}, allowed, properties=False, windows=False))
        self.assertFalse(runner.complete({"ordinary"}, {**allowed, "new": "skip"}, properties=False, windows=False))
        self.assertFalse(runner.complete({"ordinary"}, dict.fromkeys(allowed, "other"),
                                         properties=False, windows=False))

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
