"""GitHub pagination evidence at the HTTP and public CLI boundaries."""

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.client import HTTPMessage
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from test_branch import branch, push, runs
from test_coverage import rules
from test_github import HEAD
from test_next_action import BRANCH_FLAGS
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
from project_controller.github import GitHubError, read_public_github


def response(body, *links):
    reply = Response(body)
    reply.headers = HTTPMessage()
    for field in links:
        reply.headers.add_header("Link", field)
    return reply


class LinkPaginationTests(unittest.TestCase):
    def coverage(self, *links):
        pages = []
        suites = f"{REPO}/commits/{HEAD}/check-suites"

        def urlopen(request, *, timeout):
            url = urlsplit(request.full_url)
            self.assertEqual((url.scheme, url.netloc), ("https", "api.github.com"))
            if url.path == RULES:
                query = parse_qs(url.query)
                page = int(query["page"][0])
                pages.append(page)
                self.assertEqual(query, {"per_page": ["100"], "page": [str(len(pages))]})
                if page == 1:
                    return response([], *links)
                self.assertEqual(page, 2)
                return response(rules(("Lint", None)))
            fixtures = {
                BRANCH: branch()[0], WORKFLOWS: runs(push())[0], PROTECTION: {"checks": []},
                CHECKS: {"total_count": 0, "check_runs": []}, STATUS: [],
                suites: {"total_count": 0, "check_suites": []},
            }
            return response(fixtures[url.path])

        out, err = io.StringIO(), io.StringIO()
        argv = ["pc", "example/project", *BRANCH_FLAGS, "--coverage", "--next-action"]
        with patch("sys.argv", argv), patch("project_controller.github.urlopen", urlopen), \
                redirect_stdout(out), redirect_stderr(err):
            code = main()
        self.assertEqual((code, err.getvalue()), (0, ""))
        return json.loads(out.getvalue()), pages

    def test_unquoted_next_preserves_second_page_required_check(self):
        # The link supplies the relation only: its endpoint and page number are not instructions.
        report, pages = self.coverage('<https://other.example/unused?page=99>; rel=next')
        self.assertEqual(report["coverage"]["status"], "missing")
        self.assertEqual([(r["context"], r["status"]) for r in report["coverage"]["requirements"]],
                         [("Lint", "missing")])
        self.assertEqual(report["next_action"]["kind"], "verify_coverage")
        self.assertEqual(pages, [1, 2])

    def test_illegible_pagination_does_not_confirm_complete_rules(self):
        report, pages = self.coverage('<page2>; rel="next')
        self.assertEqual(pages, [1])
        self.assertEqual(report["coverage"]["status"], "unknown")
        self.assertIn("rulesets", report["coverage"]["issues"])
        self.assertEqual(report["next_action"]["kind"], "verify_coverage")

    def read(self, *links):
        with patch("project_controller.github.urlopen", return_value=response([{}], *links)):
            return read_public_github("repos/example/project/actions/runs")

    def test_valid_next_relations(self):
        for fields in (
            ('<p2>; rel="next"',),
            ('<p2>; rel=next',),
            ('<p2> ; ReL \t=  "NeXt"',),
            ('<p2>; rel="alternate   NEXT"',),
            ('<p1>; rel=prev, <p2>; rel=next',),
            ('<p1>; rel=prev', '<p2>; rel=next'),
            ('<p2>; rel=next', '<p1>; rel=prev'),
            ('<p2?q=a,b;c>; title="a, b; \\"quoted\\""; rel=next',),
        ):
            with self.subTest(fields=fields):
                self.assertEqual(self.read(*fields), ([{}], True))

    def test_absence_or_unrelated_relations_do_not_request_another_page(self):
        for fields in (
            (),
            ('<p1>; rel=prev', '<p9>; rel="last"'),
            ('<p1>; rel="next-archive"',),
            ('<p1>; rel=prev; x-rel="next"',),
            ('<p1>; rel=prev; title="a, b; rel=next"',),
            ('<p1>; rel=last; title="see <p2>; rel=\\"next\\""',),
            ('<p1?x=1,2;rel=next>; rel=last',),
            ('<p1>; rel="https://relations.example/next"',),
        ):
            with self.subTest(fields=fields):
                self.assertEqual(self.read(*fields), ([{}], False))

    def test_nonempty_broken_fields_are_not_end_of_pagination(self):
        for fields in (
            ('p2; rel=next',),
            ('<p2>; rel=',),
            ('<p2>; rel="next',),
            ('<p1>; rel=prev', 'broken'),
            ('<p2>; rel=next, broken',),
        ):
            with self.subTest(fields=fields), self.assertRaises(GitHubError):
                self.read(*fields)

    def test_next_anchored_to_the_current_request_keeps_page_two(self):
        current = f"https://api.github.com{RULES}?per_page=100&page=1"
        for anchor in (current, ""):
            with self.subTest(anchor=anchor):
                report, pages = self.coverage(f'<https://other.example/unused?page=99>; '
                                              f'rel="next"; anchor="{anchor}"')
                self.assertEqual(report["coverage"]["status"], "missing")
                self.assertEqual(
                    [(r["context"], r["status"]) for r in report["coverage"]["requirements"]],
                    [("Lint", "missing")],
                )
                self.assertEqual(report["next_action"]["kind"], "verify_coverage")
                self.assertEqual(pages, [1, 2])

    def test_unresolved_anchored_next_is_not_evidence_of_complete_or_missing_rules(self):
        for anchor in ("?per_page=100&page=1", f"//api.github.com{RULES}?per_page=100&page=1",
                       f"https://api.github.com{RULES}?page=1&per_page=100"):
            with self.subTest(anchor=anchor):
                report, pages = self.coverage(f'<page2>; rel=next; anchor="{anchor}"')
                self.assertEqual(report["coverage"]["status"], "unknown")
                self.assertIn("rulesets", report["coverage"]["issues"])
                self.assertEqual(report["next_action"]["kind"], "verify_coverage")
                self.assertEqual(pages, [1])

    def test_anchored_metadata_does_not_obscure_unanchored_next(self):
        for fields in (
            ('<not-current>; rel=next; anchor="?page=3", <page2>; rel=next',),
            ('<not-current>; rel=next; anchor="?page=3"', '<page2>; rel=next'),
            ('<page2>; rel=next', '<not-current>; rel=next; anchor="?page=3"'),
            ('<not-current>; rel=alternate; anchor="?page=3"', '<page2>; rel=next'),
        ):
            with self.subTest(fields=fields):
                report, pages = self.coverage(*fields)
                self.assertEqual(report["coverage"]["status"], "missing")
                self.assertEqual(pages, [1, 2])
