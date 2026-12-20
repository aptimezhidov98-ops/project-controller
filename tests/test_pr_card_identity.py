"""Offline CLI regressions for contradictory pull request card numbers."""

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from functools import partial
from unittest.mock import patch
from urllib.parse import urlsplit

from test_github import HEAD, OTHER_HEAD, pull_request, workflow
from test_shared_rate_limit import REPO, WORKFLOWS, Response

from project_controller.__main__ import main
from project_controller.wait import wait_for_runs

PR = f"{REPO}/pulls/1"
RUNS = (WORKFLOWS, {"total_count": 1, "workflow_runs": [workflow(number=1)]})


def poll(first, last):
    return [(PR, first), RUNS, (PR, last)]


class PullRequestCardIdentityTests(unittest.TestCase):
    def invoke(self, script, *, wait=False):
        calls = []
        out, err = io.StringIO(), io.StringIO()
        now = 0

        def sleep(seconds):
            nonlocal now
            now += seconds

        def urlopen(request, *, timeout):
            path = urlsplit(request.full_url).path
            index = len(calls)
            calls.append(path)
            self.assertLess(index, len(script), f"Unexpected request: {path}")
            expected_path, value = script[index]
            self.assertEqual(path, expected_path)
            return Response(value)

        argv = ["pc", "example/project", "1", "--next-action", "--history", "unused-offline-history"]
        if wait:
            argv += ["--wait", "--timeout", "60"]
        fake_wait = partial(wait_for_runs, clock=lambda: now, sleep=sleep)
        with patch("sys.argv", argv), patch("project_controller.github.urlopen", urlopen), \
                patch("project_controller.__main__.wait_for_runs", fake_wait), \
                patch("project_controller.__main__.capture_baseline"), \
                patch("project_controller.__main__.compare_and_save", return_value={"status": "first"}) as save, \
                redirect_stdout(out), redirect_stderr(err):
            code = main()
        output = out.getvalue()
        report = json.loads(output) if output else None
        return code, report, err.getvalue(), calls, save.call_count

    def assert_rejected(self, script, expected_paths, *, wait=False):
        code, report, err, calls, saved = self.invoke(script, wait=wait)
        self.assertEqual(
            (code, report and report["summary"], report and report.get("wait_reason"), calls, saved),
            (1, None, None, expected_paths, 0),
        )
        self.assertIsNone(report)
        self.assertTrue(err.strip())

    def test_explicit_mismatch_on_first_or_final_card(self):
        matching = dict(pull_request(), number=1)
        wrong = dict(pull_request(), number=2)
        cases = [(wrong, matching, [PR]), (matching, wrong, [PR, WORKFLOWS, PR])]
        for first, last, expected_paths in cases:
            with self.subTest(first=first["number"], last=last["number"]):
                self.assert_rejected(poll(first, last), expected_paths)

    def test_explicit_malformed_number_is_not_absent_or_equal(self):
        matching = dict(pull_request(), number=1)
        for number in (True, 1.0, "1", None, 0, []):
            with self.subTest(value=number, type=type(number).__name__):
                self.assert_rejected(poll(matching, dict(pull_request(), number=number)),
                                     [PR, WORKFLOWS, PR])

    def test_wait_cannot_confirm_mismatching_card_after_prior_poll(self):
        matching = dict(pull_request(), number=1)
        for first, last, end_paths in (
            (dict(pull_request(), number=2), matching, [PR]),
            (matching, dict(pull_request(), number=2), [PR, WORKFLOWS, PR]),
        ):
            with self.subTest(first=first["number"], last=last["number"]):
                self.assert_rejected(poll(matching, matching) + poll(first, last),
                                     [PR, WORKFLOWS, PR, *end_paths], wait=True)

    def test_exact_or_omitted_number_keeps_valid_reports(self):
        matching = dict(pull_request(), number=1)
        missing = pull_request()
        for first, last in ((matching, matching), (matching, missing), (missing, matching), (missing, missing)):
            with self.subTest(first=first.get("number"), last=last.get("number")):
                code, report, err, calls, saved = self.invoke(poll(first, last))
                self.assertEqual((code, err, calls, saved), (0, "", [PR, WORKFLOWS, PR], 1))
                self.assertEqual((report["pull_request"], report["head_sha"], report["summary"]),
                                 (1, HEAD, "passed"))
        code, report, err, calls, saved = self.invoke(poll(matching, matching) * 2, wait=True)
        self.assertEqual((code, err, calls, saved), (0, "", [PR, WORKFLOWS, PR] * 2, 1))
        self.assertEqual((report["summary"], report["wait_reason"]), ("passed", "completed"))

    def test_closed_and_changed_head_still_stop_the_report(self):
        matching = dict(pull_request(), number=1)
        closed = dict(pull_request(state="closed"), number=1)
        moved = dict(pull_request(OTHER_HEAD), number=1)
        for first, last, expected_paths in (
            (closed, matching, [PR]),
            (matching, closed, [PR, WORKFLOWS, PR]),
            (matching, moved, [PR, WORKFLOWS, PR]),
        ):
            with self.subTest(first=first, last=last):
                self.assert_rejected(poll(first, last), expected_paths)


if __name__ == "__main__":
    unittest.main()
