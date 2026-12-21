"""Public CLI regression checks for terminal facts across incomplete waits."""

import json
import tempfile
import unittest
from pathlib import Path
from urllib.error import HTTPError, URLError

import test_wait_attempt_freshness as fixtures
from test_wait_attempt_freshness import row


class WaitHistoryOrderTests(unittest.TestCase):
    def invoke(self, pages, history, **options):
        return fixtures.WaitAttemptFreshnessTests().invoke(pages, history=history, **options)

    def test_conflict_survives_pending_absence_unknown_and_lone_retry_in_any_order(self):
        old = [row(3)]
        failure, pending, missing, unknown, retry = (
            [row(3, "failure")], [row(3, "in_progress")], [], [row(None)], [row(4)])
        cases = ((failure, pending), (pending, failure), (failure, missing),
                 (failure, unknown, missing), (failure, retry, pending), (retry, failure, missing),
                 (pending, missing, unknown))
        for target in ("pr", "branch"):
            for pages in cases:
                for stop in ("timeout", "request_limit", "rate_limited"):
                    with self.subTest(target=target, pages=pages, stop=stop), \
                            tempfile.TemporaryDirectory() as history:
                        self.assertEqual(self.invoke([old, old], history, target=target)[0], 0)
                        path, = Path(history).glob("*.json")
                        before = json.loads(path.read_bytes())
                        options = {
                            "budget": 3 * len(pages) if stop == "request_limit" else 45,
                            "timeout": 20 * (len(pages) - 1) + 1 if stop == "timeout" else 300,
                            "limit_after": stop == "rate_limited",
                        }
                        code, report = self.invoke(pages, history, target=target, **options)
                        self.assertEqual((code, report["wait_reason"], report["next_action"]["kind"]),
                                         (3, stop, "recheck"))
                        after = json.loads(path.read_bytes())
                        self.assertEqual(after["workflow_runs"], before["workflow_runs"])
                        self.assertEqual(after["summary"], before["summary"])
                        code, repeat = self.invoke([old, old], history, target=target)
                        self.assertEqual(code, 3 if failure in pages else 0)
                        self.assertEqual(repeat["comparison"].get("reason"),
                                         "attempt_conflict" if failure in pages else None)
                        self.assertEqual(self.invoke([retry, retry], history, target=target)[0], 0)

    def test_completed_peer_cannot_erase_a_previously_observed_history_conflict(self):
        old, failure, peer = [row(3)], [row(3, "failure")], [row(1, run_id=20)]
        with tempfile.TemporaryDirectory() as history:
            self.assertEqual(self.invoke([old, old], history)[0], 0)
            code, report = self.invoke([failure, peer, peer], history)
            self.assertEqual((code, report["wait_reason"], report["summary"],
                              report["comparison"].get("reason"), report["next_action"]["kind"]),
                             (3, "completed", "inconclusive", "attempt_conflict", "recheck"))
            self.assertEqual(self.invoke([old, old], history)[0], 3)

    def test_crossed_terminal_observations_without_any_prior_history_still_conflict(self):
        old, failure, retry, peer = [row(3)], [row(3, "failure")], [row(4)], [row(1, run_id=20)]
        with tempfile.TemporaryDirectory() as history:
            code, report = self.invoke([old, retry, failure, peer, peer], history, budget=15)
            self.assertEqual((code, report["wait_reason"], report["comparison"].get("reason")),
                             (3, "attempt_conflict", "attempt_conflict"))
            self.assertEqual(self.invoke([old, old], history)[0], 3)
            self.assertEqual(self.invoke([retry, retry], history)[0], 0)

    def test_confirmed_higher_retry_resolves_earlier_contradiction_in_same_wait(self):
        old, failure, retry = [row(3)], [row(3, "failure")], [row(4)]
        with tempfile.TemporaryDirectory() as history:
            self.assertEqual(self.invoke([old, old], history)[0], 0)
            code, report = self.invoke([failure, retry, retry], history)
            self.assertEqual((code, report["wait_reason"], report["summary"]), (0, "completed", "passed"))
            self.assertNotIn("terminal_observations", report)

    def test_transport_failure_keeps_proven_conflict_for_the_next_process(self):
        old, opposite, retry = [row(3)], [row(3, "failure")], [row(4)]
        errors = (URLError("fixture detail not for display"), TimeoutError(),
                  HTTPError("https://api.github.com/", 503, "fixture", {}, None))
        for target in ("pr", "branch"):
            for error in errors:
                for initial in ("existing", "new", "baseline_only"):
                    with self.subTest(target=target, error=type(error), initial=initial), \
                            tempfile.TemporaryDirectory() as history:
                        previous = None
                        if initial != "new":
                            self.assertEqual(self.invoke([old, old], history, target=target)[0], 0)
                            saved, = Path(history).glob("*.json")
                            previous = json.loads(saved.read_bytes())
                        pages = [opposite] if initial == "baseline_only" else [old, opposite]
                        code, out, err = self.invoke(pages, history, target=target, error_after=error)
                        self.assertEqual((code, out), (1, ""))
                        self.assertIn("GitHub request failed (HTTP 503)" if isinstance(error, HTTPError)
                                      else "GitHub network request failed", err)
                        self.assertNotIn("fixture detail", err)
                        saved, = Path(history).glob("*.json")
                        checkpoint = json.loads(saved.read_bytes())
                        if previous is None:
                            self.assertNotIn("workflow_runs", checkpoint)
                        else:
                            self.assertEqual(checkpoint["workflow_runs"], previous["workflow_runs"])
                            self.assertEqual(checkpoint["summary"], previous["summary"])
                        code, report = self.invoke([old, old], history, target=target)
                        self.assertEqual((code, report["summary"], report["comparison"].get("reason")),
                                         (3, "inconclusive", "attempt_conflict"))
                        self.assertEqual(self.invoke([retry, retry], history, target=target)[0], 0)

    def test_uncontradicted_observation_does_not_create_interrupted_history(self):
        old = [row(3)]
        with tempfile.TemporaryDirectory() as history:
            code, out, _ = self.invoke([old], history, error_after=URLError("fixture"))
            self.assertEqual((code, out), (1, ""))
            self.assertFalse(list(Path(history).glob("*.json")))

    def test_interrupted_wait_without_requested_history_keeps_error_contract(self):
        old, opposite = [row(3)], [row(3, "failure")]
        code, out, err = self.invoke([old, opposite], None, error_after=URLError("fixture"))
        self.assertEqual((code, out), (1, ""))
        self.assertIn("GitHub network request failed", err)
