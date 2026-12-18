"""CLI regressions for contradictory check-run and check-suite scope evidence."""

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

SUITES = f"{REPO}/commits/{HEAD}/check-suites"
SUITE_ID = 3601
APP_ID = 37


def check_run(context, *, run_id=13, app=APP_ID):
    return {"id": run_id, "name": context, "head_sha": HEAD,
            "app": {"id": app}, "check_suite": {"id": SUITE_ID}}


class CheckSuiteScopeEvidenceTests(unittest.TestCase):
    def invoke(self, requirements, *, checks=(), statuses=(), suite_ids=None):
        reads = branch_reads(push()) + [
            (RULES, rules(*requirements)),
            (PROTECTION, {"checks": []}),
            (CHECKS, {"total_count": len(checks), "check_runs": list(checks)}),
            (STATUS, list(statuses)),
        ]
        if suite_ids is not None:
            reads.append((SUITES, {"total_count": len(suite_ids),
                                   "check_suites": [{"id": suite_id} for suite_id in suite_ids]}))
        reads.append((BRANCH, branch()[0]))
        calls = []

        def urlopen(request, *, timeout):
            url = urlsplit(request.full_url)
            self.assertEqual((url.scheme, url.netloc), ("https", "api.github.com"))
            self.assertLess(len(calls), len(reads), f"extra endpoint: {url.path}")
            path, body = reads[len(calls)]
            self.assertEqual(url.path, path)
            query = {}
            if path == WORKFLOWS:
                query = {"head_sha": [HEAD], "event": ["push"], "branch": ["release/one"],
                         "per_page": ["100"], "page": ["1"]}
            elif path in (RULES, CHECKS, STATUS):
                query = {"per_page": ["100"], "page": ["1"]}
            elif path == SUITES:
                query = {"per_page": ["1"]}
            self.assertEqual(parse_qs(url.query), query)
            calls.append(path)
            return Response(body)

        out, err = io.StringIO(), io.StringIO()
        argv = ["pc", "example/project", *BRANCH_FLAGS, "--coverage", "--next-action"]
        with patch("sys.argv", argv), patch("project_controller.github.urlopen", urlopen), \
                redirect_stdout(out), redirect_stderr(err):
            code = main()
        self.assertEqual((code, err.getvalue()), (0, ""))
        self.assertEqual(calls, [path for path, _ in reads])
        report = json.loads(out.getvalue())
        self.assertEqual((report["head_sha"], report["summary"]), (HEAD, "passed"))
        self.assertEqual([run["id"] for run in report["workflow_runs"]], [10])
        return report

    def test_check_runs_and_zero_suites_cannot_prove_missing_context(self):
        report = self.invoke((("Build", None), ("Lint", None)),
                             checks=[check_run("Build")], suite_ids=[])
        coverage = report["coverage"]
        self.assertEqual(coverage["status"], "unknown")
        self.assertIn("check_runs_scope", coverage["issues"])
        rows = {r["context"]: (r["status"], r["observed_as"]) for r in coverage["requirements"]}
        self.assertEqual(rows, {"Build": ("observed", ["check_run"]), "Lint": ("unknown", [])})
        self.assertEqual(report["next_action"]["kind"], "verify_coverage")

    def test_zero_suites_and_no_check_runs_is_consistent_even_with_commit_statuses(self):
        for statuses in ([], [{"id": 27, "context": "Deploy"}]):
            with self.subTest(statuses=statuses):
                requirements = [("Lint", None)] + ([("Deploy", None)] if statuses else [])
                report = self.invoke(requirements, statuses=statuses, suite_ids=[])
                coverage = report["coverage"]
                self.assertEqual((coverage["status"], coverage["issues"]), ("missing", {}))
                rows = {r["context"]: (r["status"], r["observed_as"])
                        for r in coverage["requirements"]}
                self.assertEqual(rows["Lint"], ("missing", []))
                if statuses:
                    self.assertEqual(rows["Deploy"], ("observed", ["commit_status"]))
                self.assertEqual(report["next_action"]["kind"], "verify_coverage")

    def test_one_suite_can_contain_multiple_runs_and_prove_another_check_missing(self):
        report = self.invoke((("Build", APP_ID), ("Tests", APP_ID), ("Lint", APP_ID)),
                             checks=[check_run("Build"), check_run("Tests", run_id=14)],
                             suite_ids=[SUITE_ID])
        coverage = report["coverage"]
        self.assertEqual((coverage["status"], coverage["issues"]), ("missing", {}))
        rows = {r["context"]: (r["app_id"], r["status"], r["observed_as"])
                for r in coverage["requirements"]}
        self.assertEqual(rows, {"Build": (APP_ID, "observed", ["check_run"]),
                                "Tests": (APP_ID, "observed", ["check_run"]),
                                "Lint": (APP_ID, "missing", [])})

    def test_contradiction_preserves_observed_app_bound_check_and_independent_commit_status(self):
        report = self.invoke((("Build", APP_ID), ("Lint", APP_ID), ("Deploy", None)),
                             checks=[check_run("Build")],
                             statuses=[{"id": 27, "context": "Deploy"}], suite_ids=[])
        coverage = report["coverage"]
        self.assertEqual(coverage["status"], "unknown")
        self.assertEqual(set(coverage["issues"]), {"check_runs_scope"})
        rows = {r["context"]: (r["app_id"], r["status"], r["observed_as"])
                for r in coverage["requirements"]}
        self.assertEqual(rows, {"Build": (APP_ID, "observed", ["check_run"]),
                                "Deploy": (None, "observed", ["commit_status"]),
                                "Lint": (APP_ID, "unknown", [])})
        self.assertEqual(report["next_action"]["kind"], "verify_coverage")

    def test_unrelated_observed_check_is_still_evidence_against_zero_suites(self):
        report = self.invoke((("Lint", APP_ID),), checks=[check_run("Unrelated")], suite_ids=[])
        self.assertEqual(report["coverage"]["status"], "unknown")
        self.assertIn("check_runs_scope", report["coverage"]["issues"])
        row, = report["coverage"]["requirements"]
        self.assertEqual((row["context"], row["status"], row["observed_as"]), ("Lint", "unknown", []))

    def test_confirmed_coverage_still_skips_suite_scope_request(self):
        report = self.invoke((("Build", APP_ID), ("Deploy", None)),
                             checks=[check_run("Build")],
                             statuses=[{"id": 27, "context": "Deploy"}])
        self.assertEqual((report["coverage"]["status"], report["coverage"]["issues"]), ("complete", {}))
        self.assertEqual(report["next_action"]["kind"], "continue_review")
