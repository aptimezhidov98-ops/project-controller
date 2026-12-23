"""Run the full unittest suite once and verify four required Hypothesis tests passed."""

import importlib.util
import sys
import unittest

_HISTORY = "test_history_freshness_properties.HistoryFreshnessProperties."
_SNAPSHOT = "test_reservation_snapshot_properties.SnapshotCapacityProperties."
REQUIRED_PROPERTIES = frozenset({
    _HISTORY + "test_number_loss_or_rollback_blocks_a_current_same_sha_update",
    _HISTORY + "test_lower_attempt_cannot_pass_after_arbitrary_unknown_and_absent_observations",
    _HISTORY + "test_wait_history_is_independent_of_nonterminal_order",
    _SNAPSHOT + "test_exact_capacity_follows_distinct_scope_limits_and_holds",
})


class PropertyResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.passed_properties: set[str] = set()

    def addSuccess(self, test: unittest.TestCase) -> None:
        super().addSuccess(test)
        if test.id() in REQUIRED_PROPERTIES:
            self.passed_properties.add(test.id())


def main() -> int:
    if importlib.util.find_spec("hypothesis") is None:
        print("Hypothesis is required in this CI job.", file=sys.stderr)
        return 1
    suite = unittest.defaultTestLoader.discover("tests")
    result = unittest.TextTestRunner(verbosity=2, resultclass=PropertyResult).run(suite)
    assert isinstance(result, PropertyResult)
    missing = REQUIRED_PROPERTIES - result.passed_properties
    print(f"Required Hypothesis tests passed: {len(result.passed_properties)}/{len(REQUIRED_PROPERTIES)}.",
          file=sys.stderr)
    for name in sorted(missing):
        print(f"Not passed: {name}", file=sys.stderr)
    return 0 if result.wasSuccessful() and not missing else 1


if __name__ == "__main__":
    raise SystemExit(main())
