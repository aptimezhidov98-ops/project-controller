"""Branch-rules pagination consistency through the public controller CLI."""

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from test_branch import branch, push, runs
from test_coverage import rules
from test_github import HEAD
from test_link_pagination import response
from test_next_action import BRANCH_FLAGS
from test_shared_rate_limit import (
    BRANCH,
    CHECKS,
    PROTECTION,
    REPO,
    RULES,
    STATUS,
    WORKFLOWS,
)

from project_controller.__main__ import main


def rule_identity(ruleset_id, *, source_type="Repository", source="example/project"):
    return {"ruleset_id": ruleset_id, "ruleset_source_type": source_type, "ruleset_source": source}


def deletion(ruleset_id):
    return {"type": "deletion", **rule_identity(ruleset_id)}


def required(context, ruleset_id, **scope):
    return {**rules((context, None))[0], **rule_identity(ruleset_id, **scope)}


def message_pattern(operator, pattern):
    return {"type": "commit_message_pattern", **rule_identity(42),
            "parameters": {"operator": operator, "pattern": pattern}}


class RulesetPageEvidenceTests(unittest.TestCase):
    def coverage(self, page_one, page_two, *, keep_protection=False):
        pages = []
        suites = f"{REPO}/commits/{HEAD}/check-suites"
        next_link = f'<https://api.github.com{RULES}?per_page=100&page=2>; rel="next"'

        def urlopen(request, *, timeout):
            url = urlsplit(request.full_url)
            self.assertEqual((url.scheme, url.netloc), ("https", "api.github.com"))
            if url.path == RULES:
                page = len(pages) + 1
                self.assertEqual(parse_qs(url.query), {"per_page": ["100"], "page": [str(page)]})
                pages.append(page)
                if page == 1:
                    return response(page_one, next_link)
                self.assertEqual(page, 2)
                return response(page_two)
            fixtures = {
                BRANCH: branch()[0],
                WORKFLOWS: runs(push())[0],
                PROTECTION: {"checks": [{"context": "Build", "app_id": -1}]} if keep_protection
                else {"checks": []},
                CHECKS: {"total_count": 0, "check_runs": []},
                STATUS: [{"id": 13, "context": "Build"}] if keep_protection else [],
                suites: {"total_count": 0, "check_suites": []},
            }
            return response(fixtures[url.path])

        out, err = io.StringIO(), io.StringIO()
        argv = ["pc", "example/project", *BRANCH_FLAGS, "--coverage", "--next-action"]
        with patch("sys.argv", argv), patch("project_controller.github.urlopen", urlopen), \
                redirect_stdout(out), redirect_stderr(err):
            code = main()
        self.assertEqual((code, err.getvalue()), (0, ""))
        self.assertEqual(pages, [1, 2])
        result = json.loads(out.getvalue())
        self.assertEqual((result["head_sha"], result["summary"]), (HEAD, "passed"))
        return result

    def test_overlapping_rules_pages_do_not_confirm_empty_coverage(self):
        repeated = deletion(42)
        result = self.coverage([repeated], [dict(repeated)])
        self.assertEqual(result["coverage"]["status"], "unknown")
        self.assertIn("rulesets", result["coverage"]["issues"])
        self.assertEqual(result["next_action"]["kind"], "verify_coverage")

    def test_stable_second_page_reveals_independently_known_rule(self):
        result = self.coverage([deletion(42)], [required("Lint", 42)])
        self.assertEqual(result["coverage"]["status"], "missing")
        self.assertEqual([(r["context"], r["status"]) for r in result["coverage"]["requirements"]],
                         [("Lint", "missing")])
        self.assertEqual(result["next_action"]["kind"], "verify_coverage")

    def test_rules_overlap_keeps_independent_classic_protection_evidence(self):
        repeated = deletion(42)
        different_field_order = dict(reversed(list(repeated.items())))
        page_one = [deletion(43), repeated]
        page_two = [different_field_order, deletion(44)]
        for first, second in ((page_one, page_two), (page_two, page_one)):
            with self.subTest(first=first):
                result = self.coverage(first, second, keep_protection=True)
                coverage = result["coverage"]
                self.assertEqual(coverage["status"], "unknown")
                self.assertIn("rulesets", coverage["issues"])
                row, = coverage["requirements"]
                self.assertEqual((row["context"], row["sources"]), ("Build", ["branch_protection"]))
                self.assertEqual((row["status"], row["observed_as"]), ("observed", ["commit_status"]))
                self.assertEqual(result["next_action"]["kind"], "verify_coverage")

    def test_duplicate_contexts_from_distinct_scoped_rules_are_valid(self):
        first = required("Build", 42)
        for second in (
            required("Build", 43),
            required("Build", 42, source_type="Organization", source="example"),
        ):
            with self.subTest(second=second):
                result = self.coverage([first], [second], keep_protection=True)
                self.assertEqual(result["coverage"]["status"], "complete")
                row, = result["coverage"]["requirements"]
                self.assertEqual((row["context"], row["status"]), ("Build", "observed"))
                self.assertEqual(row["sources"], ["branch_protection", "rulesets"])
                self.assertEqual(result["next_action"]["kind"], "continue_review")

    def test_distinct_metadata_patterns_under_the_same_ruleset_can_coexist(self):
        result = self.coverage([message_pattern("starts_with", "issue")],
                               [message_pattern("contains", "fix"), required("Lint", 42)])
        self.assertEqual(result["coverage"]["status"], "missing")
        self.assertEqual([(r["context"], r["status"]) for r in result["coverage"]["requirements"]],
                         [("Lint", "missing")])

    def test_legacy_unidentified_rules_retain_existing_policy(self):
        result = self.coverage([{"type": "deletion"}], rules(("Lint", None)))
        self.assertEqual(result["coverage"]["status"], "missing")
        self.assertEqual([(r["context"], r["status"]) for r in result["coverage"]["requirements"]],
                         [("Lint", "missing")])
