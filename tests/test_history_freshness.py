"""Public history compare-and-save invariants for observations with multiple runs."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from test_github import HEAD, pull_request, workflow
from test_shared_rate_limit import Response

from project_controller.__main__ import main
from project_controller.history import capture_baseline, compare_and_save
from project_controller.summary import summarize_runs

REPO = "example/project"


def run(run_id, attempt, status="completed", conclusion="success"):
    return {"id": run_id, "run_attempt": attempt, "name": f"CI {run_id}",
            "url": f"https://example.org/runs/{run_id}",
            "status": status, "conclusion": conclusion}


def report(runs, sha=HEAD):
    return {"repository": REPO, "pull_request": 7, "head_sha": sha,
            "summary": summarize_runs(runs), "workflow_runs": runs}


def check_transition(case, before, after, expected, *, stale=False, sha=HEAD):
    """Two overlapping readers can be modeled by capturing before the first save."""
    with tempfile.TemporaryDirectory() as temp:
        directory = Path(temp)
        if stale:
            baseline = capture_baseline(directory, REPO, 7)
        case.assertEqual(compare_and_save(directory, report(before))["status"], "first")
        snapshot, = directory.glob("*.json")
        original = snapshot.read_bytes()
        if not stale:
            baseline = capture_baseline(directory, REPO, 7)

        result = compare_and_save(directory, report(after, sha), baseline=baseline)
        written = snapshot.read_bytes()
        case.assertEqual((result["status"], written == original),
                         (expected, expected in {"not_saved", "unchanged"}))
        if expected == "changed":
            saved = json.loads(written)
            case.assertEqual((saved["workflow_runs"], saved["head_sha"], saved["generation"]),
                             (after, sha, 2))


class HistoryFreshnessTests(unittest.TestCase):
    def test_completed_second_workflow_does_not_hide_older_first_attempt(self):
        check_transition(self,
                         [run(10, 3, conclusion="failure"), run(20, 1, "in_progress", None)],
                         [run(10, 2), run(20, 1)], "not_saved")

    def test_known_rollback_survives_changes_in_other_workflows(self):
        cases = {
            "crossed attempts": ([run(20, 1)], [run(20, 4)]),
            "missing attempt": ([run(20, None)], [run(20, None)]),
            "inconclusive outcome": ([run(20, 1)], [run(20, 1, "future-status", None)]),
            "set addition": ([], [run(20, 1)]),
            "set removal": ([run(20, 1)], []),
            "set replacement": ([run(20, 1)], [run(30, 2)]),
        }
        for label, (old, new) in cases.items():
            for stale in (False, True):
                with self.subTest(case=label, stale=stale):
                    check_transition(self, [run(10, 3), *old], [*new, run(10, 2)],
                                     "not_saved", stale=stale)

    def test_current_baseline_keeps_legitimate_and_unordered_changes(self):
        for label, before, after in (
            ("same-attempt completion", [run(10, 3, "queued", None)], [run(10, 3)]),
            ("newer attempt", [run(10, 3), run(20, 1)], [run(20, 2), run(10, 3)]),
            ("disappearing run", [run(10, 3)], []),
            ("new run", [], [run(20, 1)]),
            ("known to unknown", [run(10, 3)], [run(10, None)]),
            ("unknown to known", [run(10, None)], [run(10, 2)]),
        ):
            with self.subTest(case=label):
                expected = "not_saved" if label == "known to unknown" else "changed"
                check_transition(self, before, after, expected)

    def test_current_and_stale_baseline_are_different_contracts(self):
        before = [run(10, 3), run(20, 1, "in_progress", None)]
        for label, after, sha in (
            ("another head", [run(10, 2), run(20, 1)], "b" * 40),
            ("advance plus completion at unchanged attempt", [run(10, 4), run(20, 1)], HEAD),
            ("advance plus unknown attempt", [run(10, 4), run(20, None)], HEAD),
        ):
            with self.subTest(case=label):
                expected = "not_saved" if label == "advance plus unknown attempt" else "changed"
                check_transition(self, before, after, expected, sha=sha)
                check_transition(self, before, after, "not_saved", sha=sha, stale=True)
        for stale in (False, True):
            with self.subTest(case="unambiguous advances", stale=stale):
                check_transition(self, before, [run(20, 2), run(10, 4)], "changed", stale=stale)

    def test_cli_reports_observed_success_without_overwriting_prior_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            def observe(workflows):
                responses = [Response(pull_request()), Response({"total_count": len(workflows),
                             "workflow_runs": workflows}), Response(pull_request())]
                argv = ["pc", REPO, "7", "--history", temp]
                with patch("sys.argv", argv), redirect_stdout(io.StringIO()) as out, \
                        patch("project_controller.github.urlopen", side_effect=responses):
                    code = main()
                return code, json.loads(out.getvalue())

            first_code, first = observe([dict(workflow(10, conclusion="failure"), run_attempt=3),
                                         workflow(20, status="in_progress", conclusion=None)])
            self.assertEqual((first_code, first["summary"], first["comparison"]["status"]),
                             (0, "failed", "first"))
            snapshot, = Path(temp).glob("*.json")
            original = snapshot.read_bytes()
            code, candidate = observe([workflow(20), dict(workflow(10), run_attempt=2)])
            self.assertEqual((code, candidate["summary"], candidate["comparison"]["status"]),
                             (3, "inconclusive", "not_saved"))
            self.assertEqual(snapshot.read_bytes(), original)
