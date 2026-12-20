"""Offline context baseline: distinct CI and diff evidence for one exact commit."""

import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import test_diff_coverage as inventory
import test_handoff_qa as handoff
from test_github import pull_request, workflow
from test_next_action import PR, pr_reads
from test_shared_rate_limit import JOBS

PATH = "pkg/build.py"


@unittest.skipUnless(inventory.GIT, "Git is required for the pinned context baseline")
class ContextBaselineTests(unittest.TestCase):
    def setUp(self):
        fixture = inventory.DiffCoverageTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.repo = fixture

    def snapshot_formats(self, sha):
        fixture = handoff.HandoffQATests()
        run = dict(workflow(head=sha, conclusion="failure"), run_attempt=2, name=handoff.CANARY)
        reads = [(path, pull_request(sha) if path == PR else item) for path, item in pr_reads(run)]
        reads.append((JOBS, HTTPError("url", 429, "busy", {}, None)))
        flags = ["7", "--diagnose", "--next-action"]
        with patch.object(handoff, "HEAD", sha):
            raw, _, json_calls = fixture.invoke(flags, reads, fmt="json", code=3)
            brief, _, brief_calls = fixture.invoke(flags, reads, fmt="handoff", code=3)
        self.assertEqual(json_calls, brief_calls)
        return raw, brief

    def test_pinned_handoff_keeps_incomplete_ci_separate_from_local_change_facts(self):
        self.repo.put(PATH, b"def build():\n    return False\n\ndef unchanged():\n    return 3\n")
        self.repo.put("pkg/uncertain.py", b"x = 1\n")
        base = self.repo.commit()
        self.repo.put(PATH, b"def build():\n    return True\n\ndef unchanged():\n    return 3\n")
        self.repo.put("pkg/uncertain.py", b"def not_parseable(:\n")
        result = self.repo.commit()

        raw, brief = self.snapshot_formats(result)
        self.assertEqual((raw, brief), self.snapshot_formats(result))
        snapshot = json.loads(raw)
        run, = snapshot["workflow_runs"]
        self.assertEqual((snapshot["head_sha"], snapshot["summary"], run["id"], run["run_attempt"]),
                         (result, "failed", 10, 2))
        self.assertEqual(snapshot["freshness"]["status"], "unverified")
        self.assertEqual(snapshot["next_action"]["kind"], "recheck")
        self.assertIn(f"SHA: {result}", brief)
        self.assertIn("Summary: failed", brief)
        self.assertIn("Unverified: GitHub rate limit", brief)
        self.assertIn("Next action: Recheck", brief)
        self.assertIn(handoff.CANARY, raw)
        self.assertNotIn(handoff.CANARY, brief)
        self.assertLess(len(brief.encode("utf-8")), len(raw.encode("utf-8")))
        self.assertNotIn("Location: run 10", brief)

        diff = self.repo.report(base, result, "--compare-complexity")
        self.assertEqual(diff["result_commit"], snapshot["head_sha"])
        self.assertEqual(diff["complexity"]["status"], "partial")
        good, uncertain = diff["complexity"]["files"]
        change, = good["functions"]
        self.assertEqual((good["path"], change["name"], change["change"]), (PATH, "build", "modified"))
        self.assertEqual((uncertain["path"], uncertain["reason"]), ("pkg/uncertain.py", "unparseable_source"))
        self.assertNotIn(PATH, brief)
