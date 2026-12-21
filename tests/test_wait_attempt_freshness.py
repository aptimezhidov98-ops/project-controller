"""One fixed HEAD can expose stale, repeated pages during a single CLI wait."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from functools import partial
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlsplit

from test_branch import branch, runs
from test_github import HEAD, pull_request, workflow
from test_shared_rate_limit import BRANCH, REPO, WORKFLOWS, Response

from project_controller.__main__ import main
from project_controller.wait import wait_for_branch, wait_for_runs


def row(attempt, outcome="success", run_id=10):
    pending = outcome == "in_progress"
    return dict(workflow(run_id, status="in_progress" if pending else "completed",
                         conclusion=None if pending else outcome), run_attempt=attempt)


class WaitAttemptFreshnessTests(unittest.TestCase):
    def invoke(self, pages, *, target="pr", fmt="json", history=None, timeout=300,
               budget=45, limit_after=False, hinted_before=None, error_after=None):
        """One scripted GitHub exchange per poll, with real parsing and rendering."""
        if target == "pr":
            flags, path, head, wait = ["7"], f"{REPO}/pulls/7", pull_request(), wait_for_runs
        else:
            flags = ["--branch", "release/one", "--sha", HEAD]
            path, head, wait = BRANCH, branch()[0], wait_for_branch

        script = []
        for i, page in enumerate(pages):
            if i == hinted_before:
                script.append((path, HTTPError(path, 429, "Retry later", {"Retry-After": "1"}, None)))
            if target == "branch":
                page = [dict(item, event="push", head_branch="release/one") for item in page]
            script.extend([(path, head), (WORKFLOWS, runs(*page)[0]), (path, head)])
        if limit_after:
            script.append((path, HTTPError(path, 429, "Too Many Requests", {}, None)))
        if error_after is not None:
            script.append((path, error_after))
        responses = iter(script)
        calls = []
        now = 0

        def read(request, *, timeout):
            request_path = urlsplit(request.full_url).path
            calls.append(request_path)
            response = next(responses, None)
            self.assertIsNotNone(response, f"extra HTTP call: {request_path}")
            expected_path, value = response
            self.assertEqual(request_path, expected_path)
            if isinstance(value, Exception):
                raise value
            return Response(value)

        def sleep(seconds):
            nonlocal now
            now += seconds

        if history is not None:
            flags += ["--history", str(history)]
        argv = ["pc", "example/project", *flags, "--wait", "--timeout", str(timeout),
                "--format", fmt, "--next-action"]
        out, err = io.StringIO(), io.StringIO()
        with patch("sys.argv", argv), patch("project_controller.github.urlopen", read), \
                patch(f"project_controller.__main__.{wait.__name__}",
                      partial(wait, clock=lambda: now, sleep=sleep, max_requests=budget)), \
                redirect_stdout(out), redirect_stderr(err):
            code = main()
        self.assertEqual(calls, [p for p, _ in script], "wrong number of polls or optional requests")
        if error_after is not None:
            return code, out.getvalue(), err.getvalue()
        self.assertEqual(err.getvalue(), "")
        return code, json.loads(out.getvalue()) if fmt == "json" else out.getvalue()

    def test_repeated_rollback_never_confirms_or_writes_history(self):
        failed, old = [row(3, "failure")], [row(2)]
        for target in ("pr", "branch"):
            for history_flag in (False, True):
                for fmt in ("json", "text", "handoff"):
                    with self.subTest(target=target, history=history_flag, fmt=fmt), \
                            tempfile.TemporaryDirectory() as history:
                        code, out = self.invoke([failed, old, old], target=target, fmt=fmt,
                                                history=history if history_flag else None, budget=9)
                        self.assertEqual(code, 3)
                        self.assertEqual(list(Path(history).iterdir()), [])
                        if fmt == "json":
                            self.assertEqual((out["summary"], out["wait_reason"],
                                              out["next_action"]["kind"]),
                                             ("failed", "request_limit", "recheck"))
                            run, = out["workflow_runs"]
                            self.assertEqual((run["id"], run["run_attempt"], run["conclusion"]),
                                             (10, 3, "failure"))
                            if history_flag:
                                self.assertEqual(out["comparison"]["status"], "not_saved")
                        elif fmt == "text":
                            self.assertIn("Wait result: request_limit", out)
                            self.assertIn("failure | attempt 3", out)
                        else:
                            self.assertIn("Summary: failed", out)
                            self.assertIn("Incomplete: wait request budget", out)
                            self.assertNotIn("Observed completion confirmed", out)

    def test_terminal_conflict_cannot_confirm_or_overwrite_history(self):
        for target in ("pr", "branch"):
            for fmt in ("json", "text", "handoff"):
                with self.subTest(target=target, fmt=fmt), tempfile.TemporaryDirectory() as history:
                    code, out = self.invoke([[row(3, "failure")], [row(3)], [row(3)]],
                                            target=target, fmt=fmt, history=history, budget=9)
                    self.assertEqual(code, 3)
                    quarantine, = Path(history).glob("*.json")
                    saved = json.loads(quarantine.read_bytes())
                    self.assertEqual(saved["version"], 2)
                    self.assertNotIn("workflow_runs", saved)
                    if fmt == "json":
                        self.assertEqual((out["summary"], out["wait_reason"], out["next_action"]["kind"]),
                                         ("failed", "attempt_conflict", "recheck"))
                        self.assertEqual(out["workflow_runs"][0]["conclusion"], "failure")
                    else:
                        self.assertIn("contradictory", out.lower())
                        self.assertNotIn("Observed completion confirmed", out)

    def test_terminal_conflict_survives_old_value_and_disappearing_run(self):
        clean, opposite, independent = [row(3)], [row(3, "cancelled")], [row(1, run_id=20)]
        code, out = self.invoke([clean, opposite, independent, independent, clean, clean], budget=18)
        self.assertEqual((code, out["summary"], out["wait_reason"], out["next_action"]["kind"]),
                         (3, "inconclusive", "attempt_conflict", "recheck"))

    def test_terminal_conflict_clears_only_with_confirmed_higher_completed_attempt(self):
        failed, contradictory, running, retry = (
            [row(3, "failure")], [row(3)], [row(4, "in_progress")], [row(4)])
        code, out = self.invoke([failed, contradictory, running, running], budget=12)
        self.assertEqual((code, out["wait_reason"]), (3, "attempt_conflict"))
        code, out = self.invoke([failed, contradictory, running, retry, retry], budget=15)
        self.assertEqual((code, out["wait_reason"], out["summary"]), (0, "completed", "passed"))
        self.assertEqual(out["workflow_runs"][0]["run_attempt"], 4)

    def test_timeout_and_rate_limit_keep_last_coherent_snapshot(self):
        original = [row(3, "failure"), row(1, "in_progress", 20)]
        crossed = [row(2), row(2, run_id=20)]
        for reason in ("timeout", "rate_limited"):
            with self.subTest(reason=reason):
                code, report = self.invoke([original, crossed], timeout=30 if reason == "timeout"
                                           else 300, limit_after=reason == "rate_limited")
                self.assertEqual((code, report["wait_reason"]), (3, reason))
                self.assertEqual({r["id"]: (r["run_attempt"], r["conclusion"])
                                  for r in report["workflow_runs"]},
                                 {10: (3, "failure"), 20: (1, None)})

    def test_after_rollback_two_fresh_equal_observations_can_confirm(self):
        failed, stale, retry = [row(3, "failure")], [row(2)], [row(4)]
        for recovered in (failed, retry):
            with self.subTest(recovered=recovered):
                code, report = self.invoke([failed, stale, recovered, recovered])
                self.assertEqual((code, report["wait_reason"]), (0, "completed"))
                self.assertEqual(report["workflow_runs"][0]["run_attempt"], recovered[0]["run_attempt"])

    def test_disappearance_or_unknown_does_not_forget_known_attempt(self):
        prior, stale, retry = [row(3, "failure")], [row(2)], [row(4)]
        for gap in ([], [row(None, "in_progress")]):
            with self.subTest(gap=gap):
                code, report = self.invoke([prior, gap, stale, stale, retry, retry])
                self.assertEqual((code, report["wait_reason"], report["workflow_runs"][0]["run_attempt"]),
                                 (0, "completed", 4))

    def test_known_attempt_becoming_null_cannot_confirm_even_if_repeated(self):
        failed, unknown = [row(3, "failure")], [row(None)]
        code, report = self.invoke([failed, unknown, unknown], budget=9)
        self.assertEqual((code, report["wait_reason"]), (3, "request_limit"))

    def test_unknown_without_prior_number_and_legitimate_removal_can_confirm(self):
        unknown = [row(None)]
        first, reduced = [row(3, "failure"), row(1, "in_progress", 20)], [row(1, run_id=20)]
        for pages in ([unknown, unknown], [first, reduced, reduced]):
            with self.subTest(pages=pages):
                code, report = self.invoke(pages)
                self.assertEqual((code, report["wait_reason"], report["summary"]),
                                 (0, "completed", "passed"))

    def test_crossed_poll_retains_new_evidence_without_constructing_a_snapshot(self):
        first = [row(3, "failure"), row(1, run_id=20)]
        crossed = [row(2), row(4, run_id=20)]
        still_older = [row(3, "failure"), row(3, run_id=20)]
        code, report = self.invoke([first, crossed, still_older, still_older], budget=12)
        self.assertEqual((code, report["wait_reason"]), (3, "request_limit"))
        self.assertEqual({r["id"]: (r["run_attempt"], r["conclusion"])
                          for r in report["workflow_runs"]},
                         {10: (3, "failure"), 20: (1, "success")})

    def test_rejected_poll_after_rate_limit_is_not_a_recovery(self):
        failed, old, newer = [row(3, "failure")], [row(2)], [row(4)]
        code, report = self.invoke([failed, old], hinted_before=1, budget=7)
        self.assertEqual((code, report["wait_reason"], report["summary"]),
                         (3, "rate_limited", "failed"))
        self.assertEqual(report["freshness"]["status"], "unverified")
        code, report = self.invoke([failed, old, newer, newer], hinted_before=1)
        self.assertEqual((code, report["wait_reason"], report["summary"]),
                         (0, "completed", "passed"))
        self.assertNotIn("freshness", report)

    def test_existing_history_is_byte_identical_after_incomplete_wait(self):
        seed, failed, old = [row(1)], [row(3, "failure")], [row(2)]
        with tempfile.TemporaryDirectory() as history:
            code, _ = self.invoke([seed, seed], history=history)
            self.assertEqual(code, 0)
            path, = Path(history).glob("*.json")
            before = path.read_bytes()
            code, report = self.invoke([failed, old, old], history=history, budget=9)
            self.assertEqual((code, report["comparison"]["status"]), (3, "not_saved"))
            self.assertEqual(path.read_bytes(), before)

    def test_same_attempt_can_progress_and_another_invocation_has_no_memory(self):
        active, passed = [row(3, "in_progress")], [row(3)]
        code, report = self.invoke([active, passed, passed])
        self.assertEqual((code, report["wait_reason"], report["summary"]), (0, "completed", "passed"))
        lower = [row(2)]
        code, report = self.invoke([lower, lower])
        self.assertEqual((code, report["workflow_runs"][0]["run_attempt"]), (0, 2))
