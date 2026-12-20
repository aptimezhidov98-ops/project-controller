"""Cross-invocation CI trust tests over actual local history files."""

import json
import tempfile
import unittest
from pathlib import Path

import test_wait_attempt_freshness as fixtures
from test_history_freshness import report as sampled_report
from test_history_freshness import run as saved_run
from test_wait_attempt_freshness import row

from project_controller.history import compare_and_save


class PersistedAttemptTests(unittest.TestCase):
    def wait_once(self, history, runs, *, target="pr", observations=None):
        pages = [runs, runs] if observations is None else observations
        return fixtures.WaitAttemptFreshnessTests().invoke(pages, target=target, history=history, budget=3 * len(pages))

    def test_unknown_attempt_does_not_replace_failure_or_accept_a_later_older_attempt(self):
        for target in ("pr", "branch"):
            with self.subTest(target=target), tempfile.TemporaryDirectory() as history:
                code, _ = self.wait_once(history, [row(3, "failure")], target=target)
                self.assertEqual(code, 0)
                path, = Path(history).glob("*.json")
                original = path.read_bytes()
                for attempt, reason in ((None, "attempt_unknown"), (2, "attempt_regression")):
                    code, report = self.wait_once(history, [row(attempt)], target=target)
                    self.assertEqual((code, report["summary"], report["observed_summary"],
                                      report["comparison"].get("reason"), report["next_action"]["kind"]),
                                     (3, "inconclusive", "passed", reason, "recheck"))
                    self.assertEqual(path.read_bytes(), original)
                code, report = self.wait_once(history, [row(4)], target=target)
                self.assertEqual((code, report["next_action"]["kind"]), (0, "continue_review"))

    def test_omitted_run_keeps_its_floor_after_another_run_is_saved(self):
        with tempfile.TemporaryDirectory() as history:
            peer = row(1, run_id=20)
            self.wait_once(history, [row(3, "failure"), peer])
            self.assertEqual(self.wait_once(history, [peer])[0], 0)
            code, report = self.wait_once(history, [row(2), peer])
            self.assertEqual((code, report["comparison"].get("reason"), report["next_action"]["kind"]),
                             (3, "attempt_regression", "recheck"))

    def test_conflict_stays_quarantined_across_commands_until_newer_completion(self):
        with tempfile.TemporaryDirectory() as history:
            failed, success = [row(3, "failure")], [row(3)]
            self.wait_once(history, failed)
            code, report = self.wait_once(history, success)
            self.assertEqual((code, report["comparison"].get("reason")), (3, "attempt_conflict"))
            storage, = Path(history).glob("*.json")
            recorded = json.loads(storage.read_text())
            self.assertEqual(recorded["workflow_runs"][0]["conclusion"], "failure")
            for sample in (failed, success, [row(1, run_id=20)]):
                code, report = self.wait_once(history, sample)
                self.assertEqual((code, report["comparison"].get("reason"), report["next_action"]["kind"]),
                                 (3, "attempt_conflict", "recheck"))
            sampled = compare_and_save(Path(history), sampled_report([saved_run(10, 4)]))
            self.assertEqual(sampled.get("reason"), "attempt_conflict")
            code, report = self.wait_once(history, [row(4)])
            self.assertEqual((code, report["next_action"]["kind"]), (0, "continue_review"))

    def test_initial_in_wait_conflict_keeps_evidence_without_a_trusted_snapshot(self):
        with tempfile.TemporaryDirectory() as history:
            code, report = self.wait_once(history, [], observations=[[row(3, "failure")], [row(3)], [row(3)]])
            self.assertEqual((code, report["wait_reason"]), (3, "attempt_conflict"))
            code, report = self.wait_once(history, [row(3)])
            self.assertEqual((code, report["comparison"].get("reason"), report["next_action"]["kind"]),
                             (3, "attempt_conflict", "recheck"))
