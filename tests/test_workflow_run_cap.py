"""Public CLI tests for the shared cap on filtered workflow listings."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from test_branch import branch, push
from test_github import HEAD, pull_request, workflow
from test_next_action import BRANCH_FLAGS, PR
from test_shared_rate_limit import BRANCH, WORKFLOWS, Response

from project_controller.__main__ import main

LIMIT = 1000
PAGE_SIZE = 100


def pages_of(items):
    return [items[i:i + PAGE_SIZE] for i in range(0, len(items), PAGE_SIZE)]


class WorkflowRunCapTests(unittest.TestCase):
    def records(self, target, count):
        make = push if target == "branch" else workflow
        return [make(n) for n in range(1, count + 1)]

    def invoke(self, target, pages, total, history, *, dangling=False):
        if target == "branch":
            flags = BRANCH_FLAGS
            head_path, head = BRANCH, branch()[0]
            event_query = {"event": ["push"], "branch": ["release/one"]}
        else:
            flags = ["7"]
            head_path, head = PR, pull_request()
            event_query = {"event": ["pull_request"]}
        calls = []
        page_reads = 0

        def urlopen(request, *, timeout):
            nonlocal page_reads
            url = urlsplit(request.full_url)
            calls.append(url.path)
            if url.path == head_path:
                return Response(head)
            self.assertEqual(url.path, WORKFLOWS)
            page_reads += 1
            self.assertLessEqual(page_reads, len(pages), f"unexpected workflow page {page_reads}")
            self.assertEqual(parse_qs(url.query), {
                "page": [str(page_reads)], "per_page": [str(PAGE_SIZE)],
                "head_sha": [HEAD], **event_query,
            })
            response = Response({"total_count": total, "workflow_runs": pages[page_reads - 1]})
            if page_reads < len(pages) or dangling:
                response.headers = {"Link": (
                    f'<https://api.github.com{WORKFLOWS}?page={page_reads + 1}>; rel="next"'
                )}
            return response

        out, err = io.StringIO(), io.StringIO()
        argv = ["pc", "example/project", *flags, "--next-action", "--history", str(history)]
        with patch("sys.argv", argv), patch("project_controller.github.urlopen", urlopen), \
                redirect_stdout(out), redirect_stderr(err):
            code = main()
        return code, out.getvalue(), err.getvalue(), calls, head_path

    def assert_rejected(self, target, pages, total, *, dangling=False):
        with tempfile.TemporaryDirectory() as history:
            code, out, err, calls, head = self.invoke(target, pages, total, history, dangling=dangling)
            self.assertEqual(code, 1, "unsupported listing wrongly produced a report")
            self.assertEqual(out, "")  # No summary or next action based on unsupported observations.
            self.assertTrue(err.startswith("project-controller:"), err)
            self.assertEqual(calls, [head] + [WORKFLOWS] * len(pages))
            self.assertEqual(list(Path(history).iterdir()), [])

    def assert_accepted(self, target, pages, total, expected_ids):
        with tempfile.TemporaryDirectory() as history:
            code, out, err, calls, head = self.invoke(target, pages, total, history)
            self.assertEqual((code, err), (0, ""))
            self.assertEqual(calls, [head] + [WORKFLOWS] * len(pages) + [head])
            report = json.loads(out)
            self.assertEqual((report["head_sha"], report["summary"]), (HEAD, "passed"))
            self.assertEqual([run["id"] for run in report["workflow_runs"]], expected_ids)
            self.assertEqual(report["next_action"]["kind"], "continue_review")
            snapshot, = list(Path(history).iterdir())
            self.assertEqual(json.loads(snapshot.read_text(encoding="utf-8"))["head_sha"], HEAD)

    def test_one_page_with_1001_distinct_runs_cannot_certify_a_pass(self):
        for target in ("pr", "branch"):
            with self.subTest(target=target):
                self.assert_rejected(target, [self.records(target, LIMIT + 1)], LIMIT + 1)

    def test_advertised_total_above_limit_stops_before_next_page(self):
        for target in ("pr", "branch"):
            with self.subTest(target=target):
                self.assert_rejected(target, [self.records(target, 1)], LIMIT + 1, dangling=True)

    def test_duplicates_cannot_hide_actual_one_page_overflow_with_lower_declared_count(self):
        items = self.records("pr", LIMIT)
        self.assert_rejected("pr", [[*items, items[0]]], LIMIT)

    def test_duplicates_count_toward_the_raw_limit_across_pages(self):
        items = self.records("branch", LIMIT)
        pages = pages_of(items)
        pages[-1].append(items[0])
        self.assert_rejected("branch", pages, LIMIT)

    def test_exactly_1000_rows_are_supported_and_matching_stays_scoped(self):
        for target in ("pr", "branch"):
            with self.subTest(target=target):
                items = self.records(target, LIMIT)
                highest_matching_id = LIMIT
                if target == "branch":
                    # The last row is valid evidence for another branch, not for this one.
                    items[-1] = dict(push(LIMIT, branch_name="other"), conclusion="failure")
                    highest_matching_id -= 1
                self.assert_accepted(target, pages_of(items), LIMIT, list(range(highest_matching_id, 0, -1)))

    def test_identical_cross_page_duplicate_at_raw_limit_remains_supported(self):
        # Keep existing unique-ID deduplication semantics below or at the raw cap.
        items = self.records("pr", LIMIT - 1)
        self.assert_accepted("pr", pages_of([*items, items[0]]), LIMIT - 1,
                             list(range(LIMIT - 1, 0, -1)))

    def test_next_link_on_tenth_page_never_starts_an_eleventh_request(self):
        for target in ("pr", "branch"):
            with self.subTest(target=target):
                self.assert_rejected(target, pages_of(self.records(target, LIMIT)), LIMIT,
                                     dangling=True)
