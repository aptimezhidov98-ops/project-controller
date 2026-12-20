"""CLI regressions for contradictory singleton GitHub check-suite evidence."""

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
FOREIGN_SHA = "d" * 40


class CoverageSuiteIdentityTests(unittest.TestCase):
    def cover(self, suite, *, with_reference=True, count=1, second_suite=None):
        check = {"id": 13, "name": "Build", "head_sha": HEAD, "app": {"id": APP_ID}}
        if with_reference:
            check["check_suite"] = {"id": SUITE_ID}
        checks = [check]
        if second_suite is not None:
            checks.append(dict(check, id=14, name="Unrelated", check_suite={"id": second_suite}))
        requirements = rules(("Build", APP_ID), ("Lint", APP_ID), ("Deploy", None))
        endpoints = branch_reads(push()) + [
            (RULES, requirements),
            (PROTECTION, {"checks": []}),
            (CHECKS, {"total_count": len(checks), "check_runs": checks}),
            (STATUS, [{"id": 87, "context": "Deploy"}]),
            (SUITES, {"total_count": count, "check_suites": [suite]}),
            (BRANCH, branch()[0]),
        ]
        pages = {
            WORKFLOWS: {"head_sha": [HEAD], "event": ["push"], "branch": ["release/one"],
                        "per_page": ["100"], "page": ["1"]},
            SUITES: {"per_page": ["1"]},
        }
        pages.update({path: {"per_page": ["100"], "page": ["1"]} for path in (RULES, CHECKS, STATUS)})
        responses = []
        for path, body in endpoints:
            response = Response(body)
            if path == SUITES and count > 1:
                response.headers = {"Link": f'<https://api.github.com{SUITES}?per_page=1&page=2>; rel="next"'}
            responses.append(response)
        with patch("sys.argv", ["pc", "example/project", *BRANCH_FLAGS, "--coverage", "--next-action"]), \
                patch("project_controller.github.urlopen") as urlopen, \
                redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            urlopen.side_effect = responses
            self.assertEqual(main(), 0)
        self.assertEqual(err.getvalue(), "")
        calls = [urlsplit(call.args[0].full_url) for call in urlopen.call_args_list]
        self.assertEqual([(c.scheme, c.netloc, c.path, parse_qs(c.query)) for c in calls],
                         [("https", "api.github.com", path, pages.get(path, {})) for path, _ in endpoints])
        report = json.loads(out.getvalue())
        self.assertEqual((report["head_sha"], report["summary"]), (HEAD, "passed"))
        self.assertEqual(report["next_action"]["kind"], "verify_coverage")
        coverage = report["coverage"]
        rows = {r["context"]: (r["app_id"], r["status"], r["observed_as"]) for r in coverage["requirements"]}
        self.assertEqual(set(rows), {"Build", "Deploy", "Lint"})
        self.assertEqual(rows["Build"], (APP_ID, "observed", ["check_run"]))
        self.assertEqual(rows["Deploy"], (None, "observed", ["commit_status"]))
        return coverage, rows["Lint"]

    def assert_scope_unverified(self, suite, **kwargs):
        coverage, lint = self.cover(suite, **kwargs)
        self.assertEqual((coverage["status"], set(coverage["issues"])), ("unknown", {"check_runs_scope"}))
        self.assertEqual(lint, (APP_ID, "unknown", []))

    def test_definitive_singleton_cannot_exclude_the_suite_referenced_by_a_run(self):
        self.assert_scope_unverified({"id": SUITE_ID + 1, "head_sha": HEAD})

    def test_even_matching_suite_id_cannot_confirm_scope_for_another_commit(self):
        self.assert_scope_unverified({"id": SUITE_ID, "head_sha": FOREIGN_SHA})

    def test_omitted_check_suite_reference_or_omitted_suite_sha_remains_compatible(self):
        for suite, with_reference in (({"id": SUITE_ID + 1, "head_sha": HEAD}, False),
                                      ({"id": SUITE_ID}, True)):
            with self.subTest(suite=suite, with_reference=with_reference):
                coverage, lint = self.cover(suite, with_reference=with_reference)
                self.assertEqual((coverage["status"], coverage["issues"]), ("missing", {}))
                self.assertEqual(lint, (APP_ID, "missing", []))

    def test_same_commit_on_another_branch_does_not_contradict_suite_scope(self):
        coverage, lint = self.cover({"id": SUITE_ID, "head_sha": HEAD, "head_branch": "another/ref"})
        self.assertEqual((coverage["status"], coverage["issues"]), ("missing", {}))
        self.assertEqual(lint, (APP_ID, "missing", []))


    def test_partial_sample_and_run_suite_ids_cannot_outnumber_total_count(self):
        sample = {"id": SUITE_ID + 2, "head_sha": HEAD}
        coverage, lint = self.cover(sample, count=2)
        self.assertEqual((coverage["status"], coverage["issues"]), ("missing", {}))
        self.assertEqual(lint, (APP_ID, "missing", []))
        self.assert_scope_unverified(sample, count=2, second_suite=SUITE_ID + 1)
