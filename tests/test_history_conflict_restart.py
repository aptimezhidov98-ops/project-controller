"""Preserve proven CI contradictions through partial responses and restarts."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_wait_attempt_freshness as fixtures
from test_branch import branch
from test_github import pull_request, workflow

from project_controller.history import capture_baseline, compare_and_save


class HistoryConflictRestartTests(unittest.TestCase):
    def _invoke(self, history, target, head, *samples, **options):
        pages = [[dict(workflow(10, head=head,
                                status="in_progress" if outcome is None else "completed",
                                conclusion=outcome), run_attempt=attempt)]
                 for attempt, outcome in samples]
        with patch.object(fixtures, "HEAD", head), patch.object(
            fixtures, "branch", lambda: branch(head)
        ), patch.object(fixtures, "pull_request", lambda: pull_request(head)):
            return fixtures.WaitAttemptFreshnessTests().invoke(
                pages, target=target, history=history, **options)

    def _assert_repeat_blocked(self, history, target, head):
        for fmt in ("json", "text", "handoff"):
            with self.subTest(format=fmt):
                code, report = self._invoke(history, target, head, (3, "success"),
                                            (3, "success"), fmt=fmt)
                self.assertEqual(code, 3)
                if fmt == "json":
                    self.assertEqual((report["summary"], report["next_action"]["kind"],
                                      report["comparison"].get("reason")),
                                     ("inconclusive", "recheck", "attempt_conflict"))
                else:
                    self.assertIn("contradictory", report.lower())
                    self.assertNotIn("continue reviewing", report.lower())

    def test_partial_wait_records_conflict_without_replacing_report(self):
        for target in ("pr", "branch"):
            for reason, options, samples in (
                ("timeout", {"timeout": 1}, [(3, "failure")]),
                ("request_limit", {"budget": 6}, [(3, None), (3, "failure")]),
            ):
                with self.subTest(target=target, reason=reason), tempfile.TemporaryDirectory() as history:
                    head = "a" * 40
                    good = [(3, "success")] * 2
                    self.assertEqual(self._invoke(history, target, head, *good)[0], 0)
                    storage, = Path(history).glob("*.json")
                    before = json.loads(storage.read_bytes())
                    code, partial = self._invoke(history, target, head, *samples, **options)
                    self.assertEqual((code, partial["wait_reason"], partial["summary"]),
                                     (3, reason, "failed"))
                    after = json.loads(storage.read_bytes())
                    for key in ("workflow_runs", "summary", "head_sha"):
                        self.assertEqual(after[key], before[key])
                    self._assert_repeat_blocked(history, target, head)
                    self.assertEqual(self._invoke(history, target, head, *((4, "success"),) * 2)[0], 0)

    def test_new_head_conflict_is_retained_and_does_not_replace_old_head(self):
        for target in ("pr", "branch"):
            with self.subTest(target=target), tempfile.TemporaryDirectory() as history:
                old, new, later = "b" * 40, "a" * 40, "c" * 40
                good = [(3, "success")] * 2
                self.assertEqual(self._invoke(history, target, old, *good)[0], 0)
                storage, = Path(history).glob("*.json")
                before = json.loads(storage.read_bytes())
                code, report = self._invoke(history, target, new, (3, "failure"), *good, budget=9)
                self.assertEqual((code, report["wait_reason"]), (3, "attempt_conflict"))
                after = json.loads(storage.read_bytes())
                for key in ("workflow_runs", "summary", "head_sha"):
                    self.assertEqual(after[key], before[key])
                self._assert_repeat_blocked(history, target, new)
                self.assertEqual(self._invoke(history, target, old, *good)[0], 0)
                self.assertEqual(self._invoke(history, target, later, *good)[0], 0)
                self._assert_repeat_blocked(history, target, new)
                self.assertEqual(self._invoke(history, target, new, *((4, "success"),) * 2)[0], 0)

    def test_stale_writer_cannot_replace_newer_snapshot_or_erase_other_head_conflict(self):
        with tempfile.TemporaryDirectory() as history:
            directory = Path(history)
            old, new, later = "b" * 40, "a" * 40, "c" * 40
            good = [(3, "success")] * 2
            self.assertEqual(self._invoke(history, "pr", old, *good)[0], 0)
            baseline = capture_baseline(directory, "example/project", 7)
            self.assertEqual(self._invoke(history, "pr", later, *good)[0], 0)
            storage, = directory.glob("*.json")
            current = json.loads(storage.read_bytes())
            prior = {**current, "repository": "example/project", "pull_request": 7,
                     "head_sha": new, "summary": "failed", "wait_reason": "attempt_conflict",
                     "attempt_conflicts": [{"run_id": 10, "attempt": 3}],
                     "workflow_runs": [dict(current["workflow_runs"][0], conclusion="failure")]}
            self.assertEqual(compare_and_save(directory, prior, baseline=baseline).get("reason"),
                             "attempt_conflict")
            self.assertEqual(json.loads(storage.read_bytes())["head_sha"], later)
            before_stale_retry = storage.read_bytes()
            clean = {**prior, "wait_reason": "completed", "summary": "passed",
                     "attempt_conflicts": [], "workflow_runs": current["workflow_runs"]}
            self.assertEqual(compare_and_save(directory, clean, baseline=baseline).get("reason"),
                             "attempt_conflict")
            self.assertEqual(storage.read_bytes(), before_stale_retry)
            self._assert_repeat_blocked(history, "pr", new)

    def test_bad_archive_and_exhausted_archive_fail_closed(self):
        for invalid in (False, True):
            with self.subTest(invalid=invalid), tempfile.TemporaryDirectory() as history:
                head, different = "a" * 40, "b" * 40
                good = [(3, "success")] * 2
                self.assertEqual(self._invoke(history, "pr", head, *good)[0], 0)
                storage, = Path(history).glob("*.json")
                record = json.loads(storage.read_bytes())
                archive = {f"{i:040x}": [[10, 3]] for i in range(16)}
                if invalid:
                    archive[head] = [[10, 3]]
                storage.write_text(json.dumps({**record, "version": 3, "conflicts_by_head": archive,
                                               "archive_saturated": True}))
                before = storage.read_bytes()
                if invalid:
                    code, report = self._invoke(history, "pr", head, *good)
                else:
                    code, report = self._invoke(
                        history, "pr", different, (3, "failure"), *good, budget=9)
                self.assertEqual((code, report["comparison"].get("reason"),
                                  report["next_action"]["kind"]),
                                 (3, "attempt_evidence_unavailable", "recheck"))
                self.assertEqual(storage.read_bytes(), before)

                if not invalid:
                    later_code, later = self._invoke(history, "pr", different, *good)
                    self.assertEqual((later_code, later["comparison"].get("reason")),
                                     (3, "attempt_evidence_unavailable"))
                    self.assertEqual(storage.read_bytes(), before)
                    self.assertEqual(self._invoke(history, "pr", head, *good)[0], 0)

    def test_capacity_block_does_not_disappear_when_a_slot_is_freed(self):
        with tempfile.TemporaryDirectory() as history:
            head, unknown = "a" * 40, "b" * 40
            good = [(3, "success")] * 2
            self.assertEqual(self._invoke(history, "pr", head, *good)[0], 0)
            storage, = Path(history).glob("*.json")
            self.assertEqual(self._invoke(history, "pr", head, (3, "failure"), timeout=1)[0], 3)
            record = json.loads(storage.read_bytes())
            archive = {f"{i:040x}": [[10, 3]] for i in range(15)}
            storage.write_text(json.dumps({**record, "version": 3, "conflicts_by_head": archive}))
            self.assertEqual(self._invoke(history, "pr", "d" * 40, *good)[0], 0)
            self.assertIs(json.loads(storage.read_bytes())["archive_saturated"], True)
            self.assertEqual(self._invoke(history, "pr", unknown, (3, "failure"), *good, budget=9)[0], 3)
            archived = "0" * 40
            self.assertEqual(self._invoke(history, "pr", archived, *((4, "success"),) * 2)[0], 0)
            code, report = self._invoke(history, "pr", unknown, *good)
            self.assertEqual((code, report["comparison"].get("reason")),
                             (3, "attempt_evidence_unavailable"))

    def test_switch_away_from_current_conflict_and_recover_exact_revision(self):
        with tempfile.TemporaryDirectory() as history:
            head, other = "a" * 40, "b" * 40
            good = [(3, "success")] * 2
            # Starts with an evidence-only version 2 file, not a purported complete snapshot.
            self.assertEqual(self._invoke(history, "pr", head, (3, "failure"), *good, budget=9)[0], 3)
            self.assertEqual(self._invoke(history, "pr", other, *good)[0], 0)
            self._assert_repeat_blocked(history, "pr", head)
            self.assertEqual(self._invoke(history, "pr", head, *((4, "success"),) * 2)[0], 0)
            storage, = Path(history).glob("*.json")
            self.assertNotIn("conflicts_by_head", json.loads(storage.read_bytes()))
