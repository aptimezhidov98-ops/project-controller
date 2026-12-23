"""Additional generated budget checks; the core examples run with the standard library alone."""

import unittest

from test_reservation_snapshot import check_capacity

try:
    from hypothesis import given, settings
    from hypothesis import strategies as st
except ModuleNotFoundError as error:
    if error.name != "hypothesis":
        raise
    raise unittest.SkipTest("install Hypothesis to run generated reservation snapshot checks") from error


class SnapshotCapacityProperties(unittest.TestCase):
    @settings(max_examples=30, deadline=None, derandomize=True, database=None)
    @given(other=st.integers(0, 40), held=st.integers(0, 17), estimate=st.integers(0, 75),
           beta_initialized=st.booleans())
    def test_exact_capacity_follows_distinct_scope_limits_and_holds(self, other, held, estimate, beta_initialized):
        check_capacity(self, other, held, estimate, beta_initialized)
