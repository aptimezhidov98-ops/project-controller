"""Pin CLI-visible ordering and evidence preservation before coverage refactoring."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from test_branch import branch, push
from test_coverage import check, rules
from test_github import HEAD, OTHER_HEAD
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
LIMITED = "GitHub rate limit reached. Try again later."
SKIPPED = "Skipped GitHub request after rate limit."
WORKFLOWS_ISSUE = ("required_workflows", "Required workflow rules need separate verification.")
CLASSIC_ISSUE = ("branch_protection_source",
                 "GitHub did not identify apps for some classic branch protection contexts.")
APP_ISSUE = ("app_identity", "The app identity of some matching observations is unknown.")
SCOPE_ISSUE = ("check_runs_scope", "GitHub reported check runs but no check suites for the same commit.")


def row(name, app, source, status, *observed):
    return {"context": name, "app_id": app, "sources": [source],
            "status": status, "observed_as": list(observed)}


def rules_read():
    return RULES, [{"type": "workflows"}, *rules(("Missing", None), ("Lint", None), ("Deploy", 37))]


def optional_evidence(*, scope_consistent=True):
    return [
        (CHECKS, {"total_count": 1, "check_runs": [check("Lint", 37, run_id=14)]}),
        (STATUS, [{"id": 31, "context": "dEPLOY"}]),
        (SUITES, {"total_count": int(scope_consistent),
                  "check_suites": [{"id": 4}] if scope_consistent else []}),
    ]


def mixed_rows(missing):
    return [row("Deploy", 37, "rulesets", "unknown"),
            row("Lint", None, "rulesets", "observed", "check_run"),
            row("Lint", None, "branch_protection", "unknown"),
            row("Missing", None, "rulesets", missing)]


class CoverageCharacterizationTests(unittest.TestCase):
    def invoke(self, optional, *extra_flags):
        reads = branch_reads(push()) + optional
        expected_paths = [path for path, _ in reads]
        calls = []

        def urlopen(request, *, timeout):
            request_url = urlsplit(request.full_url)
            self.assertEqual((request_url.scheme, request_url.netloc), ("https", "api.github.com"))
            self.assertLess(len(calls), len(reads), f"unexpected endpoint {request_url.path}")
            path, body = reads[len(calls)]
            self.assertEqual(request_url.path, path)
            query = {}
            if path == WORKFLOWS:
                query = {"head_sha": [HEAD], "event": ["push"], "branch": ["release/one"],
                         "per_page": ["100"], "page": ["1"]}
            elif path in (RULES, CHECKS, STATUS):
                query = {"per_page": ["100"], "page": ["1"]}
            elif path == SUITES:
                query = {"per_page": ["1"]}
            self.assertEqual(parse_qs(request_url.query), query)
            calls.append(path)
            if isinstance(body, int):
                raise HTTPError(request.full_url, body, "fixture", {}, None)
            return Response(body)

        argv = ["pc", "example/project", *BRANCH_FLAGS, "--coverage", "--next-action", *extra_flags]
        out, err = io.StringIO(), io.StringIO()
        with patch("sys.argv", argv), patch("project_controller.github.urlopen", urlopen), \
                redirect_stdout(out), redirect_stderr(err):
            code = main()
        self.assertEqual(calls, expected_paths)
        return code, out.getvalue(), err.getvalue()

    def assert_report(self, result, *, code=0):
        exit_code, out, err = result
        self.assertEqual((exit_code, err), (code, ""))
        report = json.loads(out)
        self.assertEqual((report["branch"], report["head_sha"]), ("release/one", HEAD))
        self.assertEqual([(run["id"], run["conclusion"]) for run in report["workflow_runs"]],
                         [(10, "success")])
        self.assertEqual(report["summary"], "passed" if code == 0 else "inconclusive")
        if code == 0:
            self.assertNotIn("freshness", report)
            self.assertEqual(report["next_action"]["kind"], "verify_coverage")
        else:
            self.assertEqual(report["freshness"]["status"], "unverified")
            self.assertEqual(report["next_action"]["kind"], "recheck")
        return report["coverage"]

    def assert_coverage(self, coverage, rows, issues):
        self.assertEqual(coverage["status"], "unknown")
        self.assertEqual(coverage["requirements"], rows)
        self.assertEqual(list(coverage["issues"].items()), issues)

    def test_overlap_preserves_each_source_and_suite_scope_only_changes_unseen_row(self):
        for consistent in (True, False):
            with self.subTest(suite_consistent=consistent):
                result = self.invoke([
                    rules_read(), (PROTECTION, {"checks": [], "contexts": ["Lint"]}),
                    *optional_evidence(scope_consistent=consistent), (BRANCH, branch()[0]),
                ])
                issues = [WORKFLOWS_ISSUE, CLASSIC_ISSUE, APP_ISSUE]
                if not consistent:
                    issues.append(SCOPE_ISSUE)
                self.assert_coverage(self.assert_report(result),
                                     mixed_rows("missing" if consistent else "unknown"), issues)

    def test_permission_denial_preserves_later_reads_while_429_stops_them(self):
        normal = self.invoke([rules_read(), (PROTECTION, 403), *optional_evidence(),
                              (BRANCH, branch()[0])])
        self.assert_coverage(self.assert_report(normal),
                             [item for item in mixed_rows("missing")
                              if item["sources"] != ["branch_protection"]],
                             [WORKFLOWS_ISSUE, ("branch_protection", "GitHub request failed (HTTP 403)."),
                              APP_ISSUE])
        limited = self.invoke([rules_read(), (PROTECTION, 429)])
        self.assert_coverage(self.assert_report(limited, code=3),
                             [row("Deploy", 37, "rulesets", "unknown"),
                              row("Lint", None, "rulesets", "unknown"),
                              row("Missing", None, "rulesets", "unknown")],
                             [WORKFLOWS_ISSUE, ("branch_protection", LIMITED),
                              ("check_runs", SKIPPED), ("commit_statuses", SKIPPED),
                              ("branch_head", SKIPPED)])

    def test_after_suite_gate_closing_limit_keeps_evidence_but_head_drift_discards_report(self):
        reads = [rules_read(), (PROTECTION, {"checks": [], "contexts": ["Lint"]}),
                 *optional_evidence()]
        limited = self.invoke([*reads, (BRANCH, 429)])
        self.assert_coverage(self.assert_report(limited, code=3), mixed_rows("unknown"),
                             [WORKFLOWS_ISSUE, CLASSIC_ISSUE, APP_ISSUE, ("branch_head", LIMITED)])

        with tempfile.TemporaryDirectory() as history:
            marker = Path(history) / "existing"
            marker.write_bytes(b"untouched")
            drift = self.invoke([*reads, (BRANCH, branch(OTHER_HEAD)[0])], "--history", history)
            expected = f"project-controller: Branch HEAD differs. Expected {HEAD}, found {OTHER_HEAD}.\n"
            self.assertEqual(drift, (1, "", expected))
            self.assertEqual(list(Path(history).iterdir()), [marker])
            self.assertEqual(marker.read_bytes(), b"untouched")

    def test_complete_evidence_does_not_read_check_suites(self):
        result = self.invoke([
            (RULES, rules(("Build", None))),
            (PROTECTION, {"checks": [{"context": "Build", "app_id": -1}]}),
            (CHECKS, {"total_count": 1, "check_runs": [check("Build", 37, run_id=14)]}),
            (STATUS, [{"id": 31, "context": "build"}]),
            (BRANCH, branch()[0]),
        ])
        code, out, err = result
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["coverage"], {
            "status": "complete",
            "requirements": [{
                "context": "Build", "app_id": None, "sources": ["branch_protection", "rulesets"],
                "status": "observed", "observed_as": ["check_run", "commit_status"],
            }],
            "issues": {},
        })
