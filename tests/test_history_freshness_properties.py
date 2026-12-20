"""Optional generated checks; production and default tests need only stdlib."""

import tempfile
import unittest
from pathlib import Path

import test_wait_attempt_freshness as wait_fixtures
from test_history_freshness import check_transition, report, run

from project_controller.history import compare_and_save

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
    def test_number_loss_or_rollback_blocks_a_current_same_sha_update(self, before, after):
        # Oracle operates on input facts rather than a production comparator.
        cannot_confirm = any(old is not None and key in after
                             and (after[key][0] is None or after[key][0] < old)
                             for key, (old, _) in before.items())
        terminal_conflict = any(
            old is not None and key in after and after[key][0] == old
            and state[0] == after[key][1][0] == "completed" and state[1] != after[key][1][1]
            for key, (old, state) in before.items()
        )
        expected = "not_saved" if cannot_confirm else "unchanged" if before == after else "changed"

        def rows(facts):
            return [run(key, attempt, *state) for key, (attempt, state) in facts.items()]

        if not terminal_conflict:
            check_transition(self, rows(before), rows(after), expected)
            return
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            self.assertEqual(compare_and_save(path, report(rows(before)))["status"], "first")
            outcome = compare_and_save(path, report(rows(after)))
            self.assertEqual((outcome["status"], outcome["reason"]), ("not_saved", "attempt_conflict"))

    @settings(max_examples=100, derandomize=True, deadline=None)
    @given(highest=st.integers(2, 20), gap=st.lists(st.booleans(), min_size=1, max_size=5))
    def test_lower_attempt_cannot_pass_after_arbitrary_unknown_and_absent_observations(self, highest, gap):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            peer = run(20, 1)
            first = report([run(10, highest, conclusion="failure"), peer])
            self.assertEqual(compare_and_save(path, first)["status"], "first")
            for unknown in gap:
                runs = [peer, run(10, None)] if unknown else [peer]
                check = compare_and_save(path, report(runs))
                self.assertEqual(check.get("reason"), "attempt_unknown" if unknown else None)
            old = compare_and_save(path, report([run(10, highest - 1), peer]))
            self.assertEqual((old["status"], old["reason"]), ("not_saved", "attempt_regression"))
            self.assertEqual(compare_and_save(path, report([run(10, highest + 1), peer]))["status"],
                             "changed")


    @settings(max_examples=100, derandomize=True, deadline=None)
    @given(data=st.data(), target=st.sampled_from(("pr", "branch")),
           terminal=st.sampled_from(("failure", "cancelled")), seen=st.booleans(),
           gaps=st.lists(st.sampled_from(("pending", "absent", "unknown", "peer")), max_size=6))
    def test_wait_history_is_independent_of_nonterminal_order(self, data, target, terminal, seen, gaps):
        row = wait_fixtures.row
        cli = wait_fixtures.WaitAttemptFreshnessTests()
        old = [row(3)]
        gap_rows = {"pending": [row(3, "in_progress")], "unknown": [row(None, "in_progress")],
                    "absent": [], "peer": [row(1, "in_progress", 20)]}
        pages = [[row(3, terminal)] if seen else gap_rows["pending"]]
        for gap in data.draw(st.permutations(gaps), label="nonterminal order"):
            pages.insert(data.draw(st.integers(0, len(pages)), label="position"), gap_rows[gap])
        with tempfile.TemporaryDirectory() as history:
            self.assertEqual(cli.invoke([old, old], history=history, target=target)[0], 0)
            code, incomplete = cli.invoke(pages, history=history, target=target, budget=3 * len(pages))
            self.assertEqual((code, incomplete["wait_reason"]), (3, "request_limit"))
            code, repeated = cli.invoke([old, old], history=history, target=target)
            self.assertEqual(code, 3 if seen else 0)
            self.assertEqual(repeated["comparison"].get("reason"), "attempt_conflict" if seen else None)
            self.assertNotIn("terminal_observations", repeated)
            retry = [row(4)]
            self.assertEqual(cli.invoke([retry, retry], history=history, target=target)[0], 0)
