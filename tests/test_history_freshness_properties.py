"""Optional generated checks; production and default tests need only stdlib."""

import unittest

from test_history_freshness import check_transition, run

try:
    from hypothesis import given, settings
    from hypothesis import strategies as st
except ModuleNotFoundError as exc:
    if exc.name != "hypothesis":
        raise
    raise unittest.SkipTest("install Hypothesis to run generated history checks") from exc


# Each side independently chooses its IDs, order, attempts, and outcomes.
# Small overlapping ID domains generate crossed attempts and fluctuating sets.
observations = st.dictionaries(
    st.integers(10, 13),
    st.tuples(st.one_of(st.none(), st.integers(1, 4)),
              st.sampled_from([("queued", None), ("in_progress", None),
                               ("completed", "success"), ("completed", "failure"),
                               ("future-status", None)])),
    max_size=4,
)

class HistoryFreshnessProperties(unittest.TestCase):
    @settings(max_examples=250, derandomize=True, deadline=None)
    @given(before=observations, after=observations)
    def test_only_a_proven_local_rollback_blocks_a_current_same_sha_update(self, before, after):
        # Oracle operates on input facts rather than a production comparator.
        rollbacks = [key for key, (old, _) in before.items() if old is not None
                     and key in after and after[key][0] is not None and after[key][0] < old]
        expected = "not_saved" if rollbacks else "unchanged" if before == after else "changed"

        def rows(facts):
            return [run(key, attempt, *state) for key, (attempt, state) in facts.items()]

        check_transition(self, rows(before), rows(after), expected)
