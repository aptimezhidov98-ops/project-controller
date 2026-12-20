"""Public CLI regression checks for GitHub check-run app evidence."""

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from test_branch import branch, push
from test_coverage import rules
from test_github import HEAD
from test_next_action import BRANCH_FLAGS, branch_reads
from test_shared_rate_limit import (
    BRANCH,
    CHECKS,
    PROTECTION,
    REPO,
    RULES,
    STATUS,
    WORKFLOWS,
    Response,
)

from project_controller.__main__ import main

APP_ID = 37
CONTEXT = "Build"
SUITES = f"{REPO}/commits/{HEAD}/check-suites"
ABSENT = object()


class CoverageAppEvidenceTests(unittest.TestCase):
    def invoke(self, app, *, required_app=None, statuses=(), check_suite_scope=False):
        check = {"id": 13, "name": CONTEXT, "head_sha": HEAD}
        if app is not ABSENT:
            check["app"] = app
        reads = branch_reads(push()) + [
            (RULES, rules((CONTEXT, required_app))),
            (PROTECTION, {"checks": []}),
            (CHECKS, {"total_count": 1, "check_runs": [check]}),
            (STATUS, list(statuses)),
        ]
        if check_suite_scope:
            reads.append((SUITES, {"total_count": 1, "check_suites": [{"id": 16}]}))
        reads.append((BRANCH, branch()[0]))
        observed = []

        def urlopen(request, *, timeout):
            url = urlsplit(request.full_url)
            observed.append(url.path)
            self.assertLessEqual(len(observed), len(reads), f"unexpected HTTP call: {url.path}")
            expected, value = reads[len(observed) - 1]
            self.assertEqual(url.path, expected)
            query = parse_qs(url.query)
            if expected == WORKFLOWS:
                self.assertEqual(query, {"head_sha": [HEAD], "event": ["push"],
                                         "branch": ["release/one"], "per_page": ["100"], "page": ["1"]})
            elif expected in (RULES, CHECKS, STATUS):
                self.assertEqual(query, {"per_page": ["100"], "page": ["1"]})
            elif expected == SUITES:
                self.assertEqual(query, {"per_page": ["1"]})
            return Response(value)

        out, err = io.StringIO(), io.StringIO()
        argv = ["pc", "example/project", *BRANCH_FLAGS, "--coverage", "--next-action"]
        with patch("sys.argv", argv), patch("project_controller.github.urlopen", urlopen), \
                redirect_stdout(out), redirect_stderr(err):
            code = main()
        self.assertEqual((code, err.getvalue()), (0, ""))
        self.assertEqual(observed, [path for path, _ in reads])
        result = json.loads(out.getvalue())
        self.assertEqual((result["branch"], result["head_sha"], result["summary"]),
                         ("release/one", HEAD, "passed"))
        self.assertEqual(result["next_action"]["head_sha"], HEAD)
        row, = result["coverage"]["requirements"]
        self.assertEqual((row["context"], row["app_id"]), (CONTEXT, required_app))
        return result, row

    def assert_rejects_app_evidence(self, result, row):
        self.assertEqual(result["coverage"]["status"], "unknown")
        self.assertIn("check_runs", result["coverage"]["issues"])
        self.assertEqual((row["status"], row["observed_as"]), ("unknown", []))
        self.assertIn(result["next_action"]["kind"], {"recheck", "verify_coverage"})

    def test_non_object_non_null_app_cannot_satisfy_an_unscoped_requirement(self):
        for value in (True, False, [], [{"id": APP_ID}], "not an app", APP_ID, float(APP_ID)):
            with self.subTest(value=value):
                self.assert_rejects_app_evidence(*self.invoke(value))

    def test_malformed_app_is_not_mislabeled_as_an_unknown_identity_of_a_valid_check(self):
        for value in (True, [{"id": APP_ID}], "not an app"):
            with self.subTest(value=value):
                self.assert_rejects_app_evidence(*self.invoke(value, required_app=APP_ID))

    def test_absent_or_null_app_still_counts_for_unscoped_contexts(self):
        for label, value in (("absent", ABSENT), ("null", None)):
            with self.subTest(app=label):
                result, row = self.invoke(value)
                self.assertEqual(result["coverage"]["status"], "complete")
                self.assertEqual((row["status"], row["observed_as"]), ("observed", ["check_run"]))
                self.assertEqual(result["next_action"]["kind"], "continue_review")

    def test_absent_or_null_app_does_not_confirm_a_specific_app_identity(self):
        for label, value in (("absent", ABSENT), ("null", None)):
            with self.subTest(app=label):
                result, row = self.invoke(value, required_app=APP_ID)
                self.assertEqual(result["coverage"]["status"], "unknown")
                self.assertEqual((row["status"], row["observed_as"]), ("unknown", []))
                self.assertIn("app_identity", result["coverage"]["issues"])
                self.assertNotIn("check_runs", result["coverage"]["issues"])
                self.assertEqual(result["next_action"]["kind"], "verify_coverage")

    def test_valid_id_matches_only_the_expected_app(self):
        matching, observed = self.invoke({"id": APP_ID}, required_app=APP_ID)
        self.assertEqual(matching["coverage"]["status"], "complete")
        self.assertEqual((observed["status"], observed["observed_as"]), ("observed", ["check_run"]))
        self.assertEqual(matching["next_action"]["kind"], "continue_review")
        other, missing = self.invoke({"id": APP_ID + 1}, required_app=APP_ID, check_suite_scope=True)
        self.assertEqual(other["coverage"]["status"], "missing")
        self.assertEqual((missing["status"], missing["observed_as"]), ("missing", []))
        self.assertEqual(other["next_action"]["kind"], "verify_coverage")

    def test_invalid_id_in_app_object_remains_invalid(self):
        for id in (True, False, float(APP_ID), str(APP_ID), 0, -1):
            with self.subTest(id=id):
                self.assert_rejects_app_evidence(*self.invoke({"id": id}))

    def test_independent_status_evidence_survives_malformed_check_data(self):
        result, row = self.invoke([], statuses=[{"id": 23, "context": CONTEXT}])
        self.assertEqual(result["coverage"]["status"], "unknown")
        self.assertIn("check_runs", result["coverage"]["issues"])
        self.assertEqual((row["status"], row["observed_as"]), ("observed", ["commit_status"]))
        self.assertIn(result["next_action"]["kind"], {"verify_coverage", "recheck"})
