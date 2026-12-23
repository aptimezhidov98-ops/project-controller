"""The CI proof must come from successful tests in the same full discovery."""

import io
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

from scripts import check_ci_properties as ci


def example(test_id, outcome="ok"):
    class Fixture(unittest.TestCase):
        def id(self):
            return test_id

        def runTest(self):
            if outcome in ("failure", "xfail"):
                self.fail("fixture failure")
            if outcome == "skip":
                self.skipTest("fixture skipped")
            if outcome == "error":
                raise ValueError("fixture error")

    if outcome == "xfail":
        Fixture.runTest = unittest.expectedFailure(Fixture.runTest)
    return Fixture()


class CIPropertyGuardTests(unittest.TestCase):
    def checked(self, cases, *, installed=True):
        stream = io.StringIO()
        with (redirect_stderr(stream),
              patch.object(ci.importlib.util, "find_spec", return_value=object() if installed else None),
              patch.object(unittest.defaultTestLoader, "discover", return_value=unittest.TestSuite(cases)) as discover):
            code = ci.main()
        if installed:
            discover.assert_called_once_with("tests")
        else:
            discover.assert_not_called()
        return code, stream.getvalue()

    def test_requires_four_exact_names_including_both_families(self):
        required = ci.REQUIRED_PROPERTIES
        self.assertEqual(len(required), 4)
        self.assertEqual(sum(name.startswith("test_history_freshness_properties.HistoryFreshnessProperties.")
                             for name in required), 3)
        self.assertIn("test_reservation_snapshot_properties.SnapshotCapacityProperties."
                      "test_exact_capacity_follows_distinct_scope_limits_and_holds", required)
        code, log = self.checked([example(name) for name in required] + [example("ordinary")])
        self.assertEqual(code, 0)
        self.assertIn("4/4", log)

    def test_missing_skipped_expected_failure_and_similar_name_cannot_substitute(self):
        target, *other = sorted(ci.REQUIRED_PROPERTIES)
        for outcome in ("missing", "skip", "xfail", "failure", "error"):
            with self.subTest(outcome=outcome):
                required = [example(name) for name in other]
                if outcome != "missing":
                    required.append(example(target, outcome))
                code, log = self.checked([*required, example("elsewhere." + target)])
                self.assertEqual(code, 1)
                self.assertIn("Not passed: " + target, log)

    def test_unrelated_failure_still_fails_full_suite(self):
        code, log = self.checked([*(example(name) for name in ci.REQUIRED_PROPERTIES), example("ordinary", "failure")])
        self.assertEqual(code, 1)
        self.assertIn("4/4", log)

    def test_missing_dependency_is_not_a_passing_empty_suite(self):
        code, log = self.checked([], installed=False)
        self.assertEqual(code, 1)
        self.assertIn("Hypothesis is required", log)
