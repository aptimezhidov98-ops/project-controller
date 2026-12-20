"""Ambiguous PR attachment never proves success or an attributable failure."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import test_wait_attempt_freshness as wait_fixtures
from test_beginner_check import REPO, repository, runs
from test_github import OTHER_HEAD, pull_request, workflow
from test_shared_rate_limit import Response

from project_controller.__main__ import main
from project_controller.beginner_check import check


class PRLinkUncertaintyTests(unittest.TestCase):
    def invoke(self, items, fmt, history):
        data = {"total_count": len(items), "workflow_runs": items}
        response = [Response(pull_request()), Response(data), Response(pull_request())]
        argv = ["pc", REPO, "7", "--next-action", "--format", fmt, "--history", history]
        out, err = io.StringIO(), io.StringIO()
        with (patch("sys.argv", argv), patch("project_controller.github.urlopen", side_effect=response),
              redirect_stdout(out), redirect_stderr(err)):
            code = main()
        self.assertEqual(err.getvalue(), "")
        return code, json.loads(out.getvalue()) if fmt == "json" else out.getvalue()

    def test_scoped_success_with_an_unlinked_failure_is_not_positive_evidence(self):
        items = [workflow(), dict(workflow(11, conclusion="failure"), pull_requests=[])]
        for fmt in ("json", "text", "handoff"):
            with self.subTest(fmt=fmt), tempfile.TemporaryDirectory() as history:
                code, report = self.invoke(items, fmt, history)
                self.assertEqual(code, 3)
                self.assertFalse(list(Path(history).glob("*.json")))
                if fmt == "json":
                    self.assertEqual(report["summary"], "passed")  # Linked runs only.
                    self.assertEqual(report["pr_link_uncertainty"]["ambiguous_runs"], 1)
                    self.assertEqual([run["id"] for run in report["workflow_runs"]], [10])
                    self.assertEqual(report["next_action"]["kind"], "recheck")
                else:
                    self.assertIn("1 ambiguous PR run", report)
                    self.assertNotIn("Continue reviewing", report)
                    self.assertLessEqual(len(report.encode("utf-8")), 2048)
        read = Mock(side_effect=[repository(), (pull_request(), False), runs(*items),
                                 (pull_request(), False)])
        view = check(f"https://github.com/{REPO}/pull/7", read=read)
        self.assertEqual(view.title, "Привязка проверок не подтверждена")
        self.assertIn("1", view.details)

    def test_unlinked_only_is_not_a_confirmed_empty_listing_and_wrong_sha_link_is_ambiguous(self):
        cases = (dict(workflow(11, conclusion="failure"), pull_requests=[]),
                 dict(workflow(11, conclusion="failure"), pull_requests=workflow(head=OTHER_HEAD)["pull_requests"]),
                 dict(workflow(11, conclusion="failure"), pull_requests=(
                     workflow()["pull_requests"] + workflow(head=OTHER_HEAD)["pull_requests"])))
        for item in cases:
            with self.subTest(item=item), tempfile.TemporaryDirectory() as history:
                code, report = self.invoke([item], "json", history)
                self.assertEqual((code, report["summary"], report["workflow_runs"]), (3, "no_runs", []))
                self.assertEqual(report["pr_link_uncertainty"]["ambiguous_runs"], 1)
                self.assertEqual(report["next_action"]["kind"], "recheck")

    def test_linked_failure_is_kept_even_with_unrelated_uncertainty(self):
        items = [workflow(conclusion="failure"), dict(workflow(11), pull_requests=[])]
        with tempfile.TemporaryDirectory() as history:
            code, report = self.invoke(items, "json", history)
        self.assertEqual((code, report["summary"], report["workflow_runs"][0]["id"]), (3, "failed", 10))
        read = Mock(side_effect=[repository(), (pull_request(), False), runs(*items),
                                 (pull_request(), False)])
        view = check(f"https://github.com/{REPO}/pull/7", read=read)
        self.assertEqual(view.title, "Есть ошибки в проверках")
        self.assertIn("не удалось связать", view.message)

    def test_definitely_unrelated_records_do_not_raise_uncertainty(self):
        foreign_records = [workflow(11, number=8, conclusion="failure"),
                           dict(workflow(12, conclusion="failure"), event="push", pull_requests=[]),
                           dict(workflow(13, head=OTHER_HEAD, conclusion="failure"), pull_requests=[])]
        with tempfile.TemporaryDirectory() as history:
            code, report = self.invoke([workflow(), *foreign_records], "json", history)
        self.assertEqual((code, report["summary"], report["next_action"]["kind"]), (0, "passed", "continue_review"))
        self.assertNotIn("pr_link_uncertainty", report)

    def test_stable_uncertainty_cannot_turn_into_a_completed_wait(self):
        seen = [workflow(), dict(workflow(11, conclusion="failure"), pull_requests=[])]
        code, report = wait_fixtures.WaitAttemptFreshnessTests().invoke([seen, seen], budget=6)
        self.assertEqual((code, report["summary"], report["wait_reason"], report["next_action"]["kind"]),
                         (3, "passed", "request_limit", "recheck"))
