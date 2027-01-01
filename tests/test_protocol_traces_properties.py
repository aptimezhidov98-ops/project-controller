"""Bounded generated interleavings of the independently checked offline traces."""

import unittest

import test_protocol_traces as trace

try:
    from hypothesis import given, settings
    from hypothesis import strategies as st
except ModuleNotFoundError as error:
    if error.name != "hypothesis":
        raise
    raise unittest.SkipTest("install Hypothesis to run generated protocol traces") from error

ACTIONS = st.lists(st.sampled_from(("inspect", "retry", "B", "D")), max_size=5)


class ProtocolTraceProperties(unittest.TestCase):
    @settings(max_examples=6, deadline=None, derandomize=True, database=None)
    @given(boundary=st.sampled_from(("intent", "claim", "budget", "ready", "before-fake", "accept", "lose-reply")),
           actions=ACTIONS)
    def test_budgeted_restart_trace(self, boundary, actions):
        trace.check_budgeted_trace(self, boundary, actions)

    @settings(max_examples=5, deadline=None, derandomize=True, database=None)
    @given(first=st.sampled_from(("accept", "lose-reply")), second=st.sampled_from(("before-fake", "lose-reply")),
           before=ACTIONS, after=ACTIONS)
    def test_reassigned_late_receipt_trace(self, first, second, before, after):
        trace.check_reassigned_trace(self, first, second, before, after)

    @settings(max_examples=6, deadline=None, derandomize=True, database=None)
    @given(units=st.integers(1, 70), lost=st.booleans(),
           active=st.lists(st.sampled_from(("replay", "return", "wrong")), max_size=5),
           late=st.lists(st.sampled_from(("return", "close", "replay")), max_size=5))
    def test_claim_bound_credit_trace(self, units, lost, active, late):
        trace.check_credit_trace(self, units, lost, active, late)
