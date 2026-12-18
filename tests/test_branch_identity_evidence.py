"""Reject malformed branch identity before reporting a branch's workflow evidence."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from functools import partial
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from test_branch import branch, push
from test_github import HEAD, OTHER_HEAD, pull_request, workflow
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
from project_controller.wait import wait_for_branch

PR = f"{REPO}/pulls/7"
HEAD_BRANCH = "release/one"
MISSING = object()


def malformed(value, **scope):
    run = dict(push(20, **scope), conclusion="failure")
    if value is MISSING:
        del run["head_branch"]
    else:
        run["head_branch"] = value
    return run


class BranchIdentityEvidenceTests(unittest.TestCase):
    def invoke(self, polls, *, flags=(), wait=False, pr=False, closing_sha=HEAD):
        """Script complete transport responses; the CLI may stop before reading all."""
        head_path, head = (PR, pull_request) if pr else (BRANCH, lambda sha=HEAD: branch(sha)[0])
        target_flags = ["7"] if pr else BRANCH_FLAGS
        query = {"head_sha": [HEAD], "event": ["pull_request" if pr else "push"],
                 "per_page": ["100"]}
        if not pr:
            query["branch"] = [HEAD_BRANCH]

        script = []
        for poll in polls:
            script.append((head_path, {}, head(), ()))
            total = sum(len(items) for items in poll)
            for page, items in enumerate(poll, start=1):
                link = (
                    f'<https://api.github.com{WORKFLOWS}?page={page + 1}>; rel="next"',
                ) if page < len(poll) else ()
                script.append((WORKFLOWS, {**query, "page": [str(page)]},
                               {"total_count": total, "workflow_runs": items}, link))
            script.append((head_path, {}, head(closing_sha), ()))
        if "--coverage" in flags:
            script.extend([
                (RULES, {"per_page": ["100"], "page": ["1"]}, [], ()),
                (PROTECTION, {}, {"checks": []}, ()),
                (CHECKS, {"per_page": ["100"], "page": ["1"]},
                 {"total_count": 0, "check_runs": []}, ()),
                (STATUS, {"per_page": ["100"], "page": ["1"]}, [], ()),
                (BRANCH, {}, head(), ()),
            ])

        calls = []
        now = 0

        def urlopen(request, *, timeout):
            url = urlsplit(request.full_url)
            self.assertEqual((url.scheme, url.netloc), ("https", "api.github.com"))
            self.assertLess(len(calls), len(script), f"extra HTTP call: {url.path}")
            path, expected, body, links = script[len(calls)]
            self.assertEqual((url.path, parse_qs(url.query)), (path, expected))
            calls.append((path, expected.get("page", [None])[0]))
            return response(body, *links)

        def sleep(seconds):
            nonlocal now
            now += seconds

        wait_flags = ["--wait", "--timeout", "60"] if wait else []
        argv = ["pc", "example/project", *target_flags, *wait_flags, *flags]
        out, err = io.StringIO(), io.StringIO()
        with patch("sys.argv", argv), patch("project_controller.github.urlopen", urlopen), \
                patch("project_controller.__main__.wait_for_branch",
                      partial(wait_for_branch, clock=lambda: now, sleep=sleep, max_requests=9)), \
                redirect_stdout(out), redirect_stderr(err):
            code = main()
        return code, out.getvalue(), err.getvalue(), calls

    def assert_rejected_report(self, result, earlier_calls=()):
        code, out, err, calls = result
        self.assertEqual((code, out), (1, ""))
        self.assertIn("Invalid GitHub response", err)
        self.assertEqual(calls, [*earlier_calls, (BRANCH, None), (WORKFLOWS, "1"), (WORKFLOWS, "2")])

    def test_scoped_malformed_branch_identity_cannot_fabricate_passing_branch_report(self):
        for label, value in (("array", []), ("object", {}), ("true", True), ("false", False),
                             ("int", 7), ("float", 7.0), ("absent", MISSING),
                             ("empty", ""), ("space", " "), ("mixed whitespace", "\t \r\n")):
            with self.subTest(head_branch=label):
                self.assert_rejected_report(
                    self.invoke(([[push()], [malformed(value)]],),
                                flags=("--coverage", "--next-action"))
                )

    def test_git_impossible_ref_cannot_hide_a_same_revision_push_failure(self):
        # Literal refs/heads names, independently checked with git check-ref-format.
        # Keep the CLI test independent of a Git executable.
        for value in ("release/one ", "release/a\tb", "release/a\x01b", "release/a\x7fb",
                      "release..two", "release//two", "/release/start", "release/end/",
                      "release/.other", "release/other.lock/topic", "release/end.",
                      "release/a@{b", "release/a~b", "release/a^b", "release/a:b",
                      "release/a?b", "release/a*b", "release/a[b", "release/a\\b"):
            pages = [[push()], [malformed(value)]]
            for ordered in (pages, pages[::-1]):
                with self.subTest(head_branch=value, invalid_first=ordered is not pages):
                    result = self.invoke((ordered,), flags=("--coverage", "--next-action"))
                    self.assert_rejected_report(result)
                    self.assertIn("head_branch", result[2])

    def test_invalid_ref_does_not_create_history(self):
        with tempfile.TemporaryDirectory() as history:
            root = Path(history)
            result = self.invoke(([[push()], [malformed("release//two")]],),
                                 flags=("--history", history, "--next-action"))
            self.assertEqual(list(root.iterdir()), [])
            self.assert_rejected_report(result)

    def test_rejected_late_wait_poll_and_one_shot_do_not_change_real_saved_history(self):
        def contents(directory):
            return {file.relative_to(directory): file.read_bytes()
                    for file in directory.rglob("*") if file.is_file()}

        first_poll_calls = [(BRANCH, None), (WORKFLOWS, "1"), (BRANCH, None)]
        for wait, value, earlier, optional in (
            (False, [], (), ("--coverage",)),
            (True, [], first_poll_calls, ("--diagnose",)),
            (False, "", (), ("--coverage",)),
            (True, "\t ", first_poll_calls, ("--diagnose",)),
            (True, "release/one ", first_poll_calls, ("--diagnose",)),
        ):
            with self.subTest(wait=wait, head_branch=value), tempfile.TemporaryDirectory() as history:
                root = Path(history)
                history_flags = ("--history", history)
                code, out, err, _ = self.invoke(([[dict(push(), conclusion="failure")]],),
                                                flags=history_flags)
                self.assertEqual((code, err, json.loads(out)["summary"]), (0, "", "failed"))
                before = contents(root)
                self.assertTrue(any(path.suffix == ".json" for path in before))
                bad = [[push()], [malformed(value)]]
                polls = ([[push()]], bad) if wait else (bad,)
                result = self.invoke(polls, wait=wait, flags=(*history_flags, *optional,
                                                              "--next-action"))
                self.assertEqual(contents(root), before, "invalid observation wrote history")
                self.assert_rejected_report(result, earlier_calls=earlier)

    def test_null_branch_is_a_valid_record_but_never_a_match(self):
        for first, expected_summary, expected_ids in (([], "no_runs", []),
                                                     ([push()], "passed", [10])):
            with self.subTest(summary=expected_summary):
                code, out, err, calls = self.invoke(([first, [malformed(None)]],))
                self.assertEqual((code, err), (0, ""))
                report = json.loads(out)
                self.assertEqual((report["summary"], [r["id"] for r in report["workflow_runs"]]),
                                 (expected_summary, expected_ids))
                self.assertEqual(calls[-1], (BRANCH, None))

    def test_valid_other_branch_or_decisively_unrelated_event_and_sha_still_filter(self):
        noise = [
            dict(push(20, branch_name="release/one-other"), conclusion="failure"),
            dict(malformed(MISSING), id=21, event="workflow_dispatch"),
            dict(malformed({"unexpected": "branch"}, sha=OTHER_HEAD), id=22),
            dict(malformed(""), id=23, event="pull_request"),
            dict(malformed(" ", sha=OTHER_HEAD), id=24),
            # Unicode spacing characters can be valid Git ref names.
            dict(push(25, branch_name="\u00a0\u2003"), conclusion="failure"),
            dict(malformed("release//bad"), id=26, event="pull_request"),
            dict(malformed("release/one ", sha=OTHER_HEAD), id=27),
            dict(push(28, branch_name="release/mid./名"), conclusion="failure"),
            dict(push(29, branch_name="-topic/qa+%3F"), conclusion="failure"),
        ]
        code, out, err, calls = self.invoke(([[push()], noise],))
        self.assertEqual((code, err), (0, ""))
        report = json.loads(out)
        self.assertEqual((report["summary"], [r["id"] for r in report["workflow_runs"]]),
                         ("passed", [10]))
        self.assertEqual(calls, [(BRANCH, None), (WORKFLOWS, "1"), (WORKFLOWS, "2"), (BRANCH, None)])

    def test_pull_request_uses_pr_links_and_head_without_branch_identity(self):
        code, out, err, calls = self.invoke(
            ([[workflow()], [dict(workflow(11), head_branch={}),
                              dict(workflow(12), head_branch="release//bad"), malformed([])]],), pr=True
        )
        self.assertEqual((code, err), (0, ""))
        report = json.loads(out)
        self.assertEqual((report["pull_request"], report["head_sha"], report["summary"]), (7, HEAD, "passed"))
        self.assertEqual([r["id"] for r in report["workflow_runs"]], [12, 11, 10])
        self.assertEqual(calls, [(PR, None), (WORKFLOWS, "1"), (WORKFLOWS, "2"), (PR, None)])

    def test_late_branch_head_change_still_prevents_report_and_optional_reads(self):
        code, out, err, calls = self.invoke(([[push()], [malformed(None)]],),
                                            closing_sha=OTHER_HEAD, flags=("--coverage", "--next-action"))
        self.assertEqual((code, out), (1, ""))
        self.assertIn("Branch HEAD differs", err)
        self.assertEqual(calls, [(BRANCH, None), (WORKFLOWS, "1"), (WORKFLOWS, "2"), (BRANCH, None)])
