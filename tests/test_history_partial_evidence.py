"""Public CLI checks for attempt evidence when another source is incomplete."""

import json
import tempfile
import unittest
from pathlib import Path

import test_pr_link_uncertainty
import test_shared_rate_limit
import test_wait_attempt_freshness
from test_pr_link_uncertainty import workflow
from test_shared_rate_limit import RULES


class HistoryPartialEvidenceTests(unittest.TestCase):
    def _branch(self, history, *, conclusion="success", route=None, extra=()):
        code, output, error, _ = test_shared_rate_limit.SharedRateLimitTests().invoke(
            route or {}, "--history", history, "--next-action", *extra, conclusion=conclusion)
        self.assertEqual(error, "")
        return code, output

    def _check_retained_conflict(self, initial, storage, repeated):
        recorded = json.loads(storage.read_text())
        self.assertEqual(recorded["workflow_runs"], initial["workflow_runs"])
        self.assertEqual(recorded["summary"], initial["summary"])
        self.assertIn("attempt_evidence", recorded)
        code, report = repeated()
        self.assertEqual((code, report["summary"], report["comparison"].get("reason"),
                          report["next_action"]["kind"]),
                         (3, "inconclusive", "attempt_conflict", "recheck"))

    def test_limit_in_coverage_does_not_discard_proven_same_attempt_conflict(self):
        with tempfile.TemporaryDirectory() as history:
            _, output = self._branch(history)
            storage, = Path(history).glob("*.json")
            initial = json.loads(storage.read_text())
            code, output = self._branch(history, conclusion="failure",
                                        route={RULES: None}, extra=("--coverage",))
            report = json.loads(output)
            self.assertEqual((code, report["freshness"]["status"], report["next_action"]["kind"]),
                             (3, "unverified", "recheck"))

            def repeated():
                result, output = self._branch(history)
                return result, json.loads(output)

            self._check_retained_conflict(initial, storage, repeated)

    def test_limited_wait_retains_conflict_with_previous_target_observation(self):
        cli = test_wait_attempt_freshness.WaitAttemptFreshnessTests()
        row = test_wait_attempt_freshness.row
        with tempfile.TemporaryDirectory() as history:
            success = [row(3)]
            _, initial = cli.invoke([success, success], history=history, budget=6)
            storage, = Path(history).glob("*.json")
            code, report = cli.invoke([[row(3, "failure")]], history=history,
                                      limit_after=True, budget=6)
            self.assertEqual((code, report["wait_reason"], report["freshness"]["status"]),
                             (3, "rate_limited", "unverified"))
            self._check_retained_conflict(
                initial, storage, lambda: cli.invoke([success, success], history=history, budget=6))

    def test_ambiguous_peer_does_not_discard_conflict_for_a_linked_run(self):
        cli = test_pr_link_uncertainty.PRLinkUncertaintyTests()
        with tempfile.TemporaryDirectory() as history:
            _, initial = cli.invoke([workflow()], "json", history)
            storage, = Path(history).glob("*.json")
            items = [workflow(conclusion="failure"), dict(workflow(11), pull_requests=[])]
            code, report = cli.invoke(items, "json", history)
            self.assertEqual((code, report["pr_link_uncertainty"]["ambiguous_runs"],
                              report["next_action"]["kind"]), (3, 1, "recheck"))
            self._check_retained_conflict(initial, storage,
                                          lambda: cli.invoke([workflow()], "json", history))

    def test_partial_report_without_conflict_does_not_advance_floor_or_replace_report(self):
        cli = test_pr_link_uncertainty.PRLinkUncertaintyTests()
        with tempfile.TemporaryDirectory() as history:
            cli.invoke([workflow()], "json", history)
            storage, = Path(history).glob("*.json")
            before = storage.read_bytes()
            samples = (
                [dict(workflow(), run_attempt=4), dict(workflow(11), pull_requests=[])],
                [dict(workflow(conclusion="failure"), pull_requests=[])],
            )
            for items in samples:
                self.assertEqual(cli.invoke(items, "json", history)[0], 3)
                self.assertEqual(storage.read_bytes(), before)
            code, result = cli.invoke([workflow()], "json", history)
            self.assertEqual((code, result["next_action"]["kind"]), (0, "continue_review"))

    def test_invalid_or_unreadable_history_is_visible_in_each_format_and_preserved(self):
        with tempfile.TemporaryDirectory() as history:
            code, output = self._branch(history)
            self.assertEqual((code, json.loads(output)["comparison"]["status"]), (0, "first"))
            storage, = Path(history).glob("*.json")
            invalid_generation = dict(json.loads(storage.read_text()), generation=0)
            for raw in (b'{"version":', json.dumps(invalid_generation).encode()):
                storage.write_bytes(raw)
                for fmt in ("json", "text", "handoff"):
                    with self.subTest(raw=raw, fmt=fmt):
                        code, output = self._branch(history, extra=("--format", fmt))
                        self.assertEqual(code, 3)
                        self.assertEqual(storage.read_bytes(), raw)
                        if fmt == "json":
                            report = json.loads(output)
                            self.assertEqual((report["summary"], report["observed_summary"],
                                              report["comparison"]["status"],
                                              report["next_action"]["kind"]),
                                             ("inconclusive", "passed", "unavailable", "recheck"))
                        else:
                            self.assertIn("history", output.lower())
                            self.assertIn("unavailable", output.lower())
                            self.assertNotIn("continue reviewing", output.lower())
